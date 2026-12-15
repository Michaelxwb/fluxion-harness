import asyncio
import hashlib
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from muad_api import ApiResponse, AppError, ErrorCode, InternalServiceDep, metrics, ok
from muad_api.catalog import MessageCatalog
from muad_api.context import current_trace_id
from muad_contracts import (
    ArtifactDeliveryAuditRequest,
    AttachmentRef,
    DeliveryAuditOutcome,
    DeliveryPart,
    DeliveryRequest,
    canonical_json,
)
from muad_contracts.enums import OUTBOUND_CHANNELS
from muad_contracts.im import DeliveryCommand, DeliveryKind
from muad_logging import get_logger

from ..application.delivery_permission import ConsoleDeliveryPermission
from ..application.platform_settings import resolve_platform_settings
from ..application.ports import PlatformSettingsClient
from ..application.progress import ActivityMessages
from ..application.reply_locale import ReplyLocaleSettings
from ..channels.base import (
    ArtifactDeliveryError,
    ArtifactDeliveryOutcome,
    ChannelAdapter,
    ChannelAdapterUnavailable,
    ChannelBotNotFound,
    ChannelRegistry,
    ChannelRegistryError,
    LocalDeliverySurface,
    OutboundArtifactDelivery,
)
from ..infrastructure.artifact_resolver import ArtifactGoneError, ArtifactResolverPort
from ..infrastructure.dedupe import (
    DedupeStore,
    DedupeStoreError,
    delivered_value,
    parse_delivered,
)
from ..infrastructure.streams import DeliveryStreams, DeliveryStreamsError
from .deps import (
    ArtifactResolverDep,
    ConsoleClientDep,
    DedupeStoreDep,
    DeliveryStreamsDep,
    DeliveryStreamWaitDep,
    GatewayTenantDep,
    RegistryDep,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/internal/deliveries", tags=["delivery"])

#: 幂等指纹里的 endpoint 判别键（`RULE-api-002`）：同 key 换端点必须各算各的。
DELIVERY_ENDPOINT = "/internal/deliveries"
DELIVERY_DEDUPE_PREFIX = "muad:delivery:dedupe"
DELIVERY_DEDUPE_TTL_SEC = 604800
# 占位（in-flight）TTL 远短于送达标记：进程在占位后崩溃时占位会自动过期，
# 允许 Worker 的重试真正补发，而不是被占位永久挡住。
DELIVERY_IN_FLIGHT_TTL_SEC = 30
# 长发送期间的续租节拍：上传大文件可能比占位 TTL 还长，不续租就等于放弃去重。
# 取 TTL 的 1/3 —— 偶发的一次失败不至于让占位在发送途中过期。
DELIVERY_IN_FLIGHT_RENEW_SEC = 10.0
# 已在处理中（占位存在但尚无成功键）时的有界等待：超时回可重试错误，不把占位当成功。
DELIVERY_IN_FLIGHT_WAIT_SEC = 2.0
BACKGROUND_DELIVERY_METRIC = "im_background_delivery_total"
DELIVERY_IN_FLIGHT_POLL_SEC = 0.1


@dataclass(frozen=True, slots=True)
class _Reservation:
    """本次投递的占位：键 + **所有者 token**。

    释放与升级都以 token 为条件（`infrastructure/dedupe.py` 的头注写了为什么）——过期的旧
    主人不能删掉新主人的成功标记。
    """

    key: str
    owner: str


#: 占位句柄：存储 + 占位本身。发送路径只在持有它时才允许改这个键。
_Held = tuple[DedupeStore, _Reservation]


@dataclass(frozen=True, slots=True)
class DeliveryEnvelope:
    """One delivery outcome: success/failure/unknown plus bounded part evidence."""

    accepted: bool
    delivered: bool
    outcome: str | None = None
    fallback_url: str | None = None
    error_code: str | None = None
    parts: tuple[DeliveryPart, ...] = ()


@router.post("")
async def deliver(
    body: DeliveryRequest,
    request: Request,
    registry: RegistryDep,
    dedupe: DedupeStoreDep,
    streams: DeliveryStreamsDep,
    stream_wait_sec: DeliveryStreamWaitDep,
    console: ConsoleClientDep,
    gateway_tenant: GatewayTenantDep,
    resolver: ArtifactResolverDep,
    _internal: InternalServiceDep,
) -> ApiResponse[Any]:
    """受信服务（Runtime / Worker）投递一条消息给终端用户。

    **三重校验**（2026-10-06 加固）：① 服务身份；② 租户必须是本网关部署的租户；③ 产物
    必须能按 `artifact_id` 在本租户内解析出来且存储键一致。

    **投递路径按适配器能力选择**（design §3.2）：

    - 适配器声明 `LocalDeliverySurface`（WebChat 的持久入箱/SSE 面）⇒ 本进程直接发送；
    - 其余通道 ⇒ `im.outbound` 入队 + **有界等待结果**：请求面进程不持有渠道连接/secret，
      Web-Com 之类的有状态通道由 Connector 消费。超时回可重试错误，不把"已入队"当"已送达"。
    """
    key = _dedupe_key(body)
    trace_id = current_trace_id() or ""
    settings_client = getattr(request.app.state, "settings_client", None)
    _require_gateway_tenant(body, gateway_tenant)
    # 有主动投递能力（IM 绑定）的入口才做发送前复核：撤权/换人一律不发。
    # WebChat 等通道的授权走 CHAT 身份与持久入箱，不经 `ChannelIdentity`；
    # 用 IM 的 resolve 去复核会把合法的 WebChat 交付误判为未绑定。
    if body.route.channel in OUTBOUND_CHANNELS:
        permitted = await ConsoleDeliveryPermission(console).may_deliver(
            body.route,
            tenant_id=body.tenant_id,
            agent_id=body.agent_id,
            platform_user_id=body.platform_user_id,
        )
        if not permitted:
            # 被拒绝也是一次失败的投递：计数口径与实际结果一致（聚合断言读这个计数）。
            _count_delivery("failed")
            raise AppError(ErrorCode.FORBIDDEN)
    use_stream = _uses_outbound_stream(registry, body.route.channel)
    fingerprint = _fingerprint(body)
    try:
        owner = await dedupe.reserve(key, DELIVERY_IN_FLIGHT_TTL_SEC)
    except DedupeStoreError as exc:
        # No dispatch has happened yet: return a recoverable NOT_SENT instead of sending
        # without dedupe evidence (RULE-015: unknown must not be blindly retried/resubmitted).
        logger.warning(
            "delivery_dedupe_unavailable delivery_key=%s error=%s", body.delivery_key, exc
        )
        _count_delivery("failed")
        return ok(
            request.app.state.message_catalog,
            _result(
                DeliveryEnvelope(
                    accepted=False,
                    delivered=False,
                    outcome="NOT_SENT",
                    error_code="DELIVERY_DEDUPE_UNAVAILABLE",
                )
            ),
        )
    if owner is None:
        return await _replay(request, dedupe, key, fingerprint)
    held: _Held = (dedupe, _Reservation(key=key, owner=owner))
    renew = asyncio.create_task(_keep_placeholder(dedupe, key, owner))
    try:
        outcome = await _dispatch(
            registry,
            console,
            streams,
            body,
            resolver=resolver,
            held=held,
            trace_id=trace_id,
            use_stream=use_stream,
            catalog=request.app.state.message_catalog,
            settings_client=settings_client,
            stream_wait_sec=stream_wait_sec,
        )
    finally:
        renew.cancel()
        with suppress(asyncio.CancelledError):
            await renew
    if outcome.outcome == "NOT_SENT":
        await _release(held, body.delivery_key)
        _count_delivery("failed")
        return ok(request.app.state.message_catalog, _result(outcome))
    record = {
        "fingerprint": fingerprint,
        "accepted": outcome.accepted,
        "delivered": outcome.delivered,
        "outcome": outcome.outcome,
        "fallback_url": outcome.fallback_url,
        "error_code": outcome.error_code,
        "parts": [part.model_dump(mode="json") for part in outcome.parts],
    }
    try:
        # CAS 升级：占位已被别人接管（我们发得太久、占位过期）时这一步不改键，只留痕
        # —— 东西确实发出去了，如实回报成功；但去重记录可能已落到别的请求名下。
        if not await dedupe.mark(key, owner, delivered_value(record), DELIVERY_DEDUPE_TTL_SEC):
            logger.warning("delivery_dedupe_mark_lost_ownership delivery_key=%s", body.delivery_key)
    except DedupeStoreError as exc:
        # 已真实发送：保留短 TTL 占位，最坏情况按 at-least-once 重复投递。
        logger.warning("delivery_dedupe_mark_failed delivery_key=%s error=%s", body.delivery_key, exc)
    _count_delivery("accepted" if outcome.delivered else "failed")
    return ok(request.app.state.message_catalog, _result(outcome))


def _require_gateway_tenant(body: DeliveryRequest, gateway_tenant: str) -> None:
    """投递声明的租户必须是本部署的租户：否则这条投递是在借本网关去够别人的数据。"""
    if body.tenant_id != gateway_tenant:
        logger.warning(
            "delivery_tenant_mismatch delivery_key=%s declared=%s gateway=%s",
            body.delivery_key,
            body.tenant_id,
            gateway_tenant,
        )
        raise AppError(ErrorCode.FORBIDDEN)


def _dedupe_key(body: DeliveryRequest) -> str:
    """同一 message_key 的不同目标必须各有占位/成功键，否则第二个 bot 会被当成重放。"""
    key = f"{DELIVERY_DEDUPE_PREFIX}:{body.delivery_key}"
    if body.target_key:
        key = f"{key}:{body.target_key}"
    return key


def _fingerprint(body: DeliveryRequest) -> str:
    """请求指纹（`RULE-api-002`）：规范化 JSON 的 SHA256，**含 endpoint 与 tenant_id**。

    指纹取的是**交付身份**——租户、交付键、路由、载荷形态、产物——**不含正文文本**。
    正文是任务/模型产出的**再渲染**：Worker 每次尝试都按当下的平台设置默认语言重新渲染
    （`build_delivery_message(task, locale)`），语言一变，同一任务同一个 delivery_key 就有
    了不同的文案。把正文算进指纹，会让一次**无害的重试**变成不可重试的 `409`（投递永久失败）。

    而"同键换了收件人 / 换了产物"是实打实的另一个请求：那种情况必须报
    `IDEMPOTENCY_MISMATCH`，而不是拿上一次的成功冒充这一次。
    """
    artifact = body.message.artifact
    identity: dict[str, object] = {
        "endpoint": DELIVERY_ENDPOINT,
        "tenant_id": body.tenant_id,
        "delivery_key": body.delivery_key,
        "target_key": body.target_key,
        "route": body.route.model_dump(mode="json"),
        "message_type": body.message.type,
        "artifact_ids": sorted(str(value) for value in body.artifact_ids),
        "artifact_id": str(artifact.artifact_id) if artifact is not None else None,
        "artifact_storage_key": artifact.storage_key if artifact is not None else None,
        # 多附件消息的交付身份必须包含每一条附件；否则同键换附件会被当成无害重试。
        "attachments": sorted(
            [
                str(item.artifact_id),
                item.storage_key,
                item.checksum,
            ]
            for item in body.message.attachments
        ),
    }
    if body.file_only:
        identity["file_only"] = True
    canonical = canonical_json(identity)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _keep_placeholder(dedupe: DedupeStore, key: str, owner: str) -> None:
    """发送期间把占位续租住（有界循环，调用方在发送结束时取消它）。

    失去所有权（占位过期且已被新请求接管）即退出：此时再改这个键就是覆盖别人的状态。
    Redis 抖动只记日志并继续 —— 续租失败不该让已经开始的发送失败，最坏退化成 at-least-once。
    """
    while True:
        await asyncio.sleep(DELIVERY_IN_FLIGHT_RENEW_SEC)
        try:
            if not await dedupe.renew(key, owner, DELIVERY_IN_FLIGHT_TTL_SEC):
                logger.warning("delivery_placeholder_lost key=%s", key)
                return
        except DedupeStoreError as exc:
            logger.warning("delivery_placeholder_renew_failed key=%s error=%s", key, exc)


def _uses_outbound_stream(registry: ChannelRegistry, channel: str) -> bool:
    """本通道是否必须经 `im.outbound`（没有本进程直发能力）。

    适配器能力而不是渠道名决定路径：WebChat 声明 `LocalDeliverySurface`（持久入箱/SSE），
    其余通道（有状态连接角色持有的）一律入队。未注册的通道仍然显式失败，不入一条没人消费的流。
    """
    try:
        adapter = registry.get(channel)
    except ChannelRegistryError:
        # 本进程没有这个通道的适配器 ⇒ 它由持有连接的角色（Connector）消费。
        # 通道名受契约 `ChannelName` 约束，不存在"任意字符串入队没人消费"的面。
        return True
    return not isinstance(adapter, LocalDeliverySurface)


async def _dispatch(
    registry: ChannelRegistry,
    console: ConsoleClientDep,
    streams: DeliveryStreams,
    body: DeliveryRequest,
    *,
    resolver: ArtifactResolverPort,
    held: _Held | None,
    trace_id: str,
    use_stream: bool,
    stream_wait_sec: float,
    catalog: MessageCatalog,
    settings_client: PlatformSettingsClient | None,
) -> DeliveryEnvelope:
    if use_stream:
        return await _deliver_via_stream(
            streams, console, body, resolver=resolver, held=held,
            trace_id=trace_id, wait_sec=stream_wait_sec, catalog=catalog,
            settings_client=settings_client,
        )
    return await _send_audited(
        registry, console, body, resolver=resolver, held=held, trace_id=trace_id,
        catalog=catalog, settings_client=settings_client,
    )


async def _deliver_via_stream(
    streams: DeliveryStreams,
    console: ConsoleClientDep,
    body: DeliveryRequest,
    *,
    resolver: ArtifactResolverPort,
    held: _Held | None,
    trace_id: str,
    wait_sec: float,
    catalog: MessageCatalog,
    settings_client: PlatformSettingsClient | None,
) -> DeliveryEnvelope:
    """校验产物归属 → XADD `im.outbound` → **有界等待**结果；超时不宣称送达。"""
    try:
        verified = await _verified_body(body, resolver)
    except ArtifactGoneError as exc:
        logger.warning("delivery_artifact_unresolved delivery_key=%s error=%s", body.delivery_key, exc)
        await _release(held, body.delivery_key)
        _count_delivery("failed")
        raise AppError(ErrorCode.COMMON_NOT_FOUND) from exc
    command = await _build_command(verified, catalog, settings_client)
    try:
        await streams.enqueue(command)
    except DeliveryStreamsError as exc:
        if exc.uncertain:
            logger.warning(
                "delivery_stream_enqueue_uncertain delivery_key=%s error=%s",
                body.delivery_key,
                exc,
            )
            return DeliveryEnvelope(
                accepted=False,
                delivered=False,
                outcome="UNKNOWN",
                error_code="DELIVERY_OUTCOME_UNKNOWN",
            )
        logger.warning("delivery_stream_enqueue_failed delivery_key=%s error=%s", body.delivery_key, exc)
        await _release(held, body.delivery_key)
        return DeliveryEnvelope(
            accepted=False,
            delivered=False,
            outcome="NOT_SENT",
            error_code="DELIVERY_STREAM_UNAVAILABLE",
        )
    try:
        result = await streams.await_result(command.command_id, timeout_sec=wait_sec)
    except DeliveryStreamsError as exc:
        logger.warning("delivery_stream_result_failed delivery_key=%s error=%s", body.delivery_key, exc)
        return DeliveryEnvelope(
            accepted=False,
            delivered=False,
            outcome="UNKNOWN",
            error_code="DELIVERY_OUTCOME_UNKNOWN",
        )
    if result is None:
        logger.warning("delivery_stream_result_timeout delivery_key=%s", body.delivery_key)
        return DeliveryEnvelope(
            accepted=False,
            delivered=False,
            outcome="UNKNOWN",
            error_code="DELIVERY_OUTCOME_UNKNOWN",
        )
    envelope = _stream_envelope(result)
    audit_outcome: DeliveryAuditOutcome = (
        "DEGRADED"
        if envelope.outcome == "DEGRADED"
        else "DELIVERED"
        if envelope.outcome in (None, "DELIVERED")
        else "FAILED"
    )
    await _audit_delivery(
        None,
        console,
        body,
        outcome=audit_outcome,
        reason_code=envelope.error_code or "",
        trace_id=trace_id,
        route_key=_route_key_from(result),
    )
    return envelope


async def _render_message(
    message: Any,
    catalog: MessageCatalog,
    *,
    settings_client: PlatformSettingsClient | None,
    tenant_id: str,
) -> Any:
    """终态空正文按 status/error_code 渲染（消息目录是 Gateway 的资产）。"""
    if message.type != "terminal" or str(message.text).strip():
        return message
    locale = await _terminal_locale(settings_client, tenant_id, catalog)
    if message.status == "CANCELLED":
        text = _activity_messages(catalog.file_path, locale).fixed("stopped")
    elif message.error_code == "RUN_ABANDONED":
        text = _activity_messages(catalog.file_path, locale).fixed("broken_stream")
    elif message.error_code:
        text = catalog.message(message.error_code, locale)
    elif message.status == "FAILED":
        text = catalog.message(str(ErrorCode.COMMON_INTERNAL_ERROR), locale)
    else:
        text = ""
    return message.model_copy(update={"text": text})


async def _terminal_locale(
    settings_client: PlatformSettingsClient | None,
    tenant_id: str,
    catalog: MessageCatalog,
) -> str:
    """Only the empty-terminal fallback needs the tenant locale; degrade to catalog default."""
    if settings_client is None:
        return catalog.default_locale
    try:
        snapshot = await settings_client.fetch_snapshot(tenant_id=tenant_id)
        return resolve_platform_settings(snapshot).locale.default_locale
    except Exception as exc:  # noqa: BLE001 —— 文案保底不得因设置面失败阻断投递
        code = getattr(exc, "code", type(exc).__name__)
        logger.warning(
            "delivery_terminal_locale_unavailable tenant=%s code=%s",
            tenant_id,
            code,
        )
        if isinstance(settings_client, ReplyLocaleSettings):
            return await settings_client.fallback(tenant_id, catalog.default_locale)
        return catalog.default_locale


@lru_cache(maxsize=8)
def _activity_messages(catalog_path: Path, locale: str) -> ActivityMessages:
    return ActivityMessages(Path(catalog_path), locale)


async def _build_command(
    body: DeliveryRequest,
    catalog: MessageCatalog,
    settings_client: PlatformSettingsClient | None,
) -> DeliveryCommand:
    """交付请求 → 出站命令（渠道中立；reply 目标由 Connector 按 message/route 解析）。

    终态（`type=terminal`）的空正文在这里按 `status`/`error_code` 渲染：消息目录是 Gateway
    的资产，Runtime/投递泵只带已持久的事实（状态与错误码），不复制文案。
    """
    message = body.message
    artifact = message.artifact
    run_id = UUID(body.run_id) if body.run_id else None
    message = await _render_message(
        message,
        catalog,
        settings_client=settings_client,
        tenant_id=body.tenant_id,
    )
    if message.type in ("terminal", "question"):
        kind = DeliveryKind.TERMINAL
    else:
        kind = DeliveryKind.ARTIFACT if artifact is not None else DeliveryKind.TEXT
    return DeliveryCommand(
        command_id=uuid4(),
        channel=body.route.channel,
        tenant_id=body.tenant_id,
        bot_id=body.route.bot_id,
        run_id=run_id,
        message_id=body.message_id,
        external_conversation_id=body.route.external_conversation_id,
        external_user_id=body.route.external_user_id,
        kind=kind,
        text=message.text,
        payload={"question": True} if message.type == "question" else {},
        artifact=artifact,
        attachments=tuple(message.attachments),
        file_only=body.file_only,
        delivery_key=body.delivery_key,
        target_key=body.target_key,
        delivery_attempt_id=body.delivery_attempt_id,
        delivery_epoch=body.delivery_epoch,
        created_at=datetime.now(UTC),
    )


def _stream_envelope(result: dict[str, Any]) -> DeliveryEnvelope:
    """Connector result → one strict delivery envelope, preserving part evidence."""
    status = str(result.get("status", ""))
    parts = _parts_from(result)
    code = str(result.get("code") or "") or None
    reason = code or status or "CONNECTOR_RESULT_UNAVAILABLE"
    if parts is None:
        return DeliveryEnvelope(
            accepted=False,
            delivered=False,
            outcome="UNKNOWN",
            error_code="DELIVERY_PARTS_INVALID",
        )
    if status == "DELIVERED":
        return DeliveryEnvelope(True, True, None, parts=parts)
    if status == "DEGRADED":
        fallback = result.get("fallback_url")
        return DeliveryEnvelope(
            True,
            True,
            "DEGRADED",
            fallback_url=fallback if isinstance(fallback, str) else None,
            error_code=code,
            parts=parts,
        )
    if status == "CANCELLED":
        return DeliveryEnvelope(False, False, "CANCELLED", error_code=reason, parts=parts)
    if status == "FAILED":
        return DeliveryEnvelope(False, False, "FAILED", error_code=reason, parts=parts)
    return DeliveryEnvelope(
        False, False, "UNKNOWN", error_code=reason, parts=parts
    )


def _parts_from(result: Mapping[str, Any]) -> tuple[DeliveryPart, ...] | None:
    raw = result.get("parts")
    if raw is None:
        return ()
    if not isinstance(raw, list):
        return None
    try:
        return tuple(DeliveryPart.model_validate(item) for item in raw)
    except ValueError:
        return None


def _success_envelope(
    outcome: ArtifactDeliveryOutcome | None,
    parts: tuple[DeliveryPart, ...] = (),
) -> DeliveryEnvelope:
    if outcome is None:
        return DeliveryEnvelope(True, True, parts=parts)
    return DeliveryEnvelope(
        accepted=outcome.outcome != "FAILED",
        delivered=outcome.outcome != "FAILED",
        outcome=outcome.outcome,
        fallback_url=outcome.fallback_url,
        error_code=outcome.reason_code or None,
        parts=parts,
    )


def _route_key_from(result: dict[str, Any]) -> str | None:
    value = result.get("route_key")
    return value if isinstance(value, str) and value else None


async def _send_audited(
    registry: ChannelRegistry,
    console: ConsoleClientDep,
    body: DeliveryRequest,
    *,
    resolver: ArtifactResolverPort,
    held: _Held | None,
    trace_id: str,
    catalog: MessageCatalog,
    settings_client: PlatformSettingsClient | None,
) -> DeliveryEnvelope:
    """发送 + 写交付审计（设计 §3.6 跳 5）。

    **审计写不进去不阻断已完成的交付**——东西已经送到用户手里了，为了一条记录去回滚送达
    是把事情做反了；但必须留 ERROR 痕迹（"交付过却查不到"比失败更难查）。
    """
    try:
        outcome, parts = await _send(
            registry,
            body,
            resolver=resolver,
            held=held,
            catalog=catalog,
            settings_client=settings_client,
        )
    except AppError as exc:
        # 失败也要留痕：这正是 E-06 断言"审计记 FAILED"的来源
        await _audit_delivery(
            registry, console, body, outcome="FAILED",
            reason_code=str(exc.code), trace_id=trace_id,
        )
        raise
    await _audit_delivery(
        registry,
        console,
        body,
        outcome=outcome.outcome if outcome is not None else "DELIVERED",
        reason_code=outcome.reason_code if outcome is not None else "",
        trace_id=trace_id,
    )
    return _success_envelope(outcome, parts)


async def _audit_delivery(
    registry: ChannelRegistry | None,
    console: ConsoleClientDep,
    body: DeliveryRequest,
    *,
    outcome: DeliveryAuditOutcome,
    reason_code: str,
    trace_id: str,
    route_key: str | None = None,
) -> None:
    """写一条交付审计。**只对产物形态**——审计表要求 `artifact_id`，而文本投递没有
    "把哪个产物交付给哪个路由"这件事可言，硬记一行只会把那张表灌满噪声。

    `route_key` **由适配器产出**（渠道私有形状不进应用层）：本进程有适配器就问它；
    经 `im.outbound` 交付时由 Connector 侧适配器在结果里回传。两处都拿不到就跳过并留痕，
    不自己拼一个"看起来像"的串。
    """
    artifacts = [
        item
        for item in (body.message.artifact, *body.message.attachments)
        if item is not None and item.artifact_id is not None
    ]
    if not artifacts:
        return
    if route_key is None:
        if registry is None:
            logger.warning("delivery_audit_skipped_no_adapter delivery_key=%s", body.delivery_key)
            return
        try:
            adapter = registry.get(body.route.channel)
        except (ChannelRegistryError, ChannelBotNotFound):
            logger.warning("delivery_audit_skipped_no_adapter delivery_key=%s", body.delivery_key)
            return
        if not isinstance(adapter, OutboundArtifactDelivery):
            logger.warning("delivery_audit_skipped_no_capability delivery_key=%s", body.delivery_key)
            return
        route_key = adapter.route_key(body.route)
    for artifact in artifacts:
        artifact_id = artifact.artifact_id
        if artifact_id is None:  # 上面的过滤已保证；这里给类型检查一个明确收窄
            continue
        try:
            await console.delivery_audit(
                ArtifactDeliveryAuditRequest(
                    artifact_id=artifact_id,
                    channel=body.route.channel,
                    route_key=route_key,
                    delivery_key=body.delivery_key,
                    outcome=outcome,
                    reason_code=reason_code,
                    trace_id=trace_id or None,
                ),
                body.tenant_id,
            )
        except AppError as exc:
            logger.error(
                "delivery_audit_write_failed delivery_key=%s code=%s",
                body.delivery_key,
                exc.code,
            )


def _result(envelope: DeliveryEnvelope) -> dict[str, Any]:
    """Delivery response body: success, definite failure and unknown share one envelope."""
    payload: dict[str, Any] = {
        "accepted": envelope.accepted,
        "duplicate": False,
        "delivered": envelope.delivered,
        "deduplicated": False,
    }
    if envelope.outcome is not None:
        payload["outcome"] = envelope.outcome
        if envelope.outcome in {"DELIVERED", "DEGRADED"} or envelope.fallback_url is not None:
            payload["fallback_url"] = envelope.fallback_url
    if envelope.error_code is not None:
        payload["error_code"] = envelope.error_code
    if envelope.parts:
        payload["parts"] = [part.model_dump(mode="json") for part in envelope.parts]
    return payload


def _count_delivery(status: str) -> None:
    """投递结果计数（标签只含状态，不含 delivery_key/正文）。"""
    metrics.inc_counter(
        BACKGROUND_DELIVERY_METRIC, 1, {"status": status}, help="Background deliveries by status"
    )


async def _replay(
    request: Request, dedupe: DedupeStore, key: str, fingerprint: str
) -> ApiResponse[Any]:
    """已存在占位/成功键：仅成功键算成功；只有占位时有界等待，超时报可重试错误。

    成功键里存着**首次交付的结果**（`outcome`/`fallback_url`）：调用方那一次没收到响应时，
    重放必须能拿回"用户实际收到了什么"——降级链接只在那一次响应里出现过，丢了就永远查不到。
    """
    deadline = time.monotonic() + DELIVERY_IN_FLIGHT_WAIT_SEC
    record = await _read_record(dedupe, key)
    while record is None:
        if time.monotonic() >= deadline:
            logger.warning("delivery_in_flight_timeout key=%s", key)
            _count_delivery("failed")
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        await asyncio.sleep(DELIVERY_IN_FLIGHT_POLL_SEC)
        record = await _read_record(dedupe, key)
    stored = record.get("fingerprint")
    if isinstance(stored, str) and stored != fingerprint:
        # 同 key 不同请求：不能拿上一次的成功冒充这一次
        logger.warning("delivery_idempotency_mismatch key=%s", key)
        raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
    _count_delivery("deduplicated")
    payload: dict[str, Any] = {
        "accepted": bool(record.get("accepted", True)),
        "duplicate": True,
        "delivered": bool(record.get("delivered", True)),
        "deduplicated": True,
    }
    outcome = record.get("outcome")
    if isinstance(outcome, str) and outcome:
        payload["outcome"] = outcome
        payload["fallback_url"] = record.get("fallback_url")
    error_code = record.get("error_code")
    if isinstance(error_code, str) and error_code:
        payload["error_code"] = error_code
    parts = record.get("parts")
    if isinstance(parts, list) and parts:
        payload["parts"] = parts
    return ok(request.app.state.message_catalog, payload)


async def _read_record(dedupe: DedupeStore, key: str) -> dict[str, object] | None:
    """读送达标记；**占位不算送达**（返回 None，调用方继续有界等待）。"""
    try:
        value = await dedupe.get_value(key)
    except DedupeStoreError as exc:
        logger.warning("delivery_dedupe_read_failed key=%s error=%s", key, exc)
        _count_delivery("failed")
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc
    return parse_delivered(value)


async def _send(
    registry: ChannelRegistry,
    body: DeliveryRequest,
    *,
    resolver: ArtifactResolverPort,
    held: _Held | None,
    catalog: MessageCatalog,
    settings_client: PlatformSettingsClient | None,
) -> tuple[ArtifactDeliveryOutcome | None, tuple[DeliveryPart, ...]]:
    """真实发送；失败时释放占位（若有）让调用方重试，未送达不宣称成功。

    两个形态共用一个出口：文本走既有的 `adapter.send`，产物走**可选出站能力**。
    产物在发送前先做**归属解析**（见 `deliver` 的文档串第 ③ 条）。
    """
    try:
        verified = await _verified_body(body, resolver)
        adapter = registry.get(verified.route.channel)
        outcome, parts = await _deliver(
            adapter, verified, catalog=catalog, settings_client=settings_client
        )
    except ArtifactGoneError as exc:
        logger.warning("delivery_artifact_unresolved delivery_key=%s error=%s", body.delivery_key, exc)
        await _release(held, body.delivery_key)
        _count_delivery("failed")
        raise AppError(ErrorCode.COMMON_NOT_FOUND) from exc
    except ChannelBotNotFound as exc:
        # 未配置/已停用 bot：与"暂时不可用"区分（设计 API-05 错误码）
        logger.warning("delivery_bot_not_found delivery_key=%s error=%s", body.delivery_key, exc)
        await _release(held, body.delivery_key)
        _count_delivery("failed")
        raise AppError(ErrorCode.BOT_NOT_FOUND) from exc
    except ArtifactDeliveryError as exc:
        # 渠道侧发不出去（含"本通道根本没有发产物的能力"）：显式失败 + 释放占位。
        # **不得静默丢**——静默丢等于告诉调用方"发成功了"。
        logger.warning("delivery_artifact_failed delivery_key=%s code=%s", body.delivery_key, exc.code)
        await _release(held, body.delivery_key)
        _count_delivery("failed")
        raise AppError(ErrorCode.ARTIFACT_DELIVERY_FAILED) from exc
    except (ChannelRegistryError, ChannelAdapterUnavailable) as exc:
        logger.warning("delivery_send_failed delivery_key=%s error=%s", body.delivery_key, exc)
        await _release(held, body.delivery_key)
        _count_delivery("failed")
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc
    except Exception as exc:
        # 官方 SDK 以任意异常回传发送失败（实测 RuntimeError: Reply ack error）；占位必须释放
        # 让 Worker 能重试，且不得宣称 accepted/delivered。
        logger.warning("delivery_send_error delivery_key=%s error=%s", body.delivery_key, type(exc).__name__)
        await _release(held, body.delivery_key)
        _count_delivery("failed")
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from exc
    return outcome, parts


async def _verified_body(body: DeliveryRequest, resolver: ArtifactResolverPort) -> DeliveryRequest:
    """产物形态投递的**归属校验**：按 `artifact_id` 在本租户内解析，用解析结果覆盖调用方声明。

    存储键从此**只有一个来源**（Runtime 的解析端点，与取件直链、Console 取件走同一处口径）；
    调用方给的那份只用来**比对**——不一致说明它要么搞错了自己发的是什么，要么在指一件它没有
    权利交付的东西。文本形态原样返回（没有产物就没有可校验的东西）。
    """
    message = body.message
    resolved_artifact = message.artifact
    if resolved_artifact is not None:
        resolved_artifact = await _resolve_attachment(
            resolved_artifact, resolver=resolver, tenant_id=body.tenant_id, body=body
        )
    resolved_attachments = [
        await _resolve_attachment(
            item, resolver=resolver, tenant_id=body.tenant_id, body=body
        )
        for item in message.attachments
    ]
    if resolved_artifact is message.artifact and not message.attachments:
        return body
    # 用**解析出来的**引用往下走：存储键、类型、文件名从此只有一个来源（Runtime 的解析端点）
    return body.model_copy(
        update={
            "message": message.model_copy(
                update={
                    "artifact": resolved_artifact,
                    "attachments": resolved_attachments,
                }
            )
        }
    )


async def _resolve_attachment(
    artifact: AttachmentRef,
    *,
    resolver: ArtifactResolverPort,
    tenant_id: str,
    body: DeliveryRequest,
) -> AttachmentRef:
    """产物/附件归属校验：必须带 `artifact_id`，存储键以解析结果为准。"""
    if artifact.artifact_id is None:
        # 契约允许 artifact_id 为空（入站方向就没有），但**交付方向必须有**：没有它就无法
        # 证明这份字节属于本租户，而降级取件链接也拼不出来。
        raise ArtifactGoneError("artifact delivery requires artifact_id")
    resolved = await resolver.resolve(artifact.artifact_id, tenant_id=tenant_id)
    if resolved.storage_key != artifact.storage_key:
        logger.warning(
            "delivery_artifact_storage_key_mismatch delivery_key=%s artifact_id=%s",
            body.delivery_key,
            artifact.artifact_id,
        )
        raise ArtifactGoneError("declared storage_key does not belong to the artifact")
    return resolved


async def _deliver(
    adapter: ChannelAdapter,
    body: DeliveryRequest,
    *,
    catalog: MessageCatalog,
    settings_client: PlatformSettingsClient | None,
) -> tuple[ArtifactDeliveryOutcome | None, tuple[DeliveryPart, ...]]:
    """按载荷形态分发。**渠道差异只活在适配器里**（RULE-im-002）：这里只问"你能不能发"。

    适配器没实现 `OutboundArtifactDelivery` = 本通道不会发产物 —— **显式失败**而不是悄悄
    换成一段文字（那会让用户以为文件发了）。降级成取件链接是**适配器内部**的决定（它会返回
    `DEGRADED` + `fallback_url`），不是这里的兜底。
    """
    message = await _render_message(
        body.message,
        catalog,
        settings_client=settings_client,
        tenant_id=body.tenant_id,
    )
    if message.attachments:
        return await _deliver_with_attachments(adapter, body, message)
    if message.type in ("text", "terminal", "question"):
        local = (
            message.model_copy(update={"type": "text"})
            if message.type == "question"
            else message
        )
        await adapter.send(body.route, local)
        return None, ()
    artifact = message.artifact
    if artifact is None:  # 契约已保证 type != text 时 artifact 必填；这里是纵深防御
        raise ArtifactDeliveryError("ARTIFACT_DELIVERY_FAILED")
    if not isinstance(adapter, OutboundArtifactDelivery):
        raise ArtifactDeliveryError("ARTIFACT_DELIVERY_FAILED")
    outcome = await adapter.deliver_artifact(
        body.route,
        artifact,
        tenant_id=body.tenant_id,
        run_id=body.run_id,
        file_only=body.file_only,
    )
    part_status: Literal["DELIVERED", "DEGRADED"] = (
        "DEGRADED" if outcome.outcome == "DEGRADED" else "DELIVERED"
    )
    part = DeliveryPart(
        kind="ATTACHMENT",
        ordinal=1,
        status=part_status,
        reason_code=outcome.reason_code or None,
    )
    return outcome, (part,)


async def _deliver_with_attachments(
    adapter: ChannelAdapter, body: DeliveryRequest, message: Any
) -> tuple[ArtifactDeliveryOutcome | None, tuple[DeliveryPart, ...]]:
    """一条消息多个附件：先发正文，再逐条发附件；保留完整分项证据。"""
    if not isinstance(adapter, OutboundArtifactDelivery):
        raise ArtifactDeliveryError("ARTIFACT_DELIVERY_FAILED")
    parts: list[DeliveryPart] = []
    if message.text or message.type == "terminal":
        await adapter.send(
            body.route,
            message.model_copy(
                update={
                    "type": "terminal" if message.type == "terminal" else "text",
                    "attachments": [],
                }
            ),
        )
        parts.append(DeliveryPart(kind="TEXT", ordinal=0, status="DELIVERED"))
    degraded: list[ArtifactDeliveryOutcome] = []
    for index, attachment in enumerate(message.attachments, start=1):
        outcome = await adapter.deliver_artifact(
            body.route,
            attachment,
            tenant_id=body.tenant_id,
            run_id=body.run_id,
            file_only=body.file_only,
        )
        part_status: Literal["DELIVERED", "DEGRADED"] = (
            "DEGRADED" if outcome.outcome == "DEGRADED" else "DELIVERED"
        )
        parts.append(
            DeliveryPart(
                kind="ATTACHMENT",
                ordinal=index,
                status=part_status,
                reason_code=outcome.reason_code or None,
            )
        )
        if outcome.outcome == "DEGRADED":
            degraded.append(outcome)
    if degraded:
        return ArtifactDeliveryOutcome(
            outcome="DEGRADED",
            fallback_url=degraded[0].fallback_url,
            reason_code=degraded[0].reason_code,
        ), tuple(parts)
    return None, tuple(parts)


async def _release(held: _Held | None, delivery_key: str) -> None:
    """释放**自己的**占位（CAS）：占位已过期并被别人接管时什么都不做。"""
    if held is None:
        return
    dedupe, reservation = held
    try:
        await dedupe.release(reservation.key, reservation.owner)
    except DedupeStoreError as exc:
        # 释放失败只能等占位 TTL 过期；此时不宣称已送达，Worker 会重试。
        logger.warning("delivery_dedupe_release_failed delivery_key=%s error=%s", delivery_key, exc)
