import asyncio
import hashlib
import json
import time
from collections.abc import Mapping, Sequence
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
    DeliveryMessage,
    DeliveryPart,
    DeliveryRequest,
    DeliveryResponse,
    canonical_json,
)
from muad_contracts.enums import OUTBOUND_CHANNELS
from muad_contracts.im import DeliveryCommand
from muad_contracts.platform_settings import PlatformSettingsClient
from muad_logging import get_logger
from muad_message_delivery import (
    delivery_evidence,
    delivery_fingerprint,
    delivery_kind,
    is_delivery_fingerprint,
)
from muad_message_delivery.receipts import cancelled_attachments, judge_receipt

from ..application.delivery_permission import ConsoleDeliveryPermission
from ..application.platform_settings import resolve_platform_settings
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
from ..infrastructure.artifact_resolver import (
    ArtifactGoneError,
    ArtifactResolveError,
    ArtifactResolverPort,
)
from ..infrastructure.dedupe import (
    IN_FLIGHT_PREFIX,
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
# 进程崩溃后占位会自动过期。过期本身不能证明没有发送。
DELIVERY_IN_FLIGHT_TTL_SEC = 30
# 长发送期间的续租节拍：上传大文件可能比占位 TTL 还长，不续租就等于放弃去重。
# 取 TTL 的 1/3 —— 偶发的一次失败不至于让占位在发送途中过期。
DELIVERY_IN_FLIGHT_RENEW_SEC = 10.0
# 进行中只做有界等待，超时保留 UNKNOWN。
DELIVERY_IN_FLIGHT_WAIT_SEC = 2.0
BACKGROUND_DELIVERY_METRIC = "im_background_delivery_total"
DELIVERY_IN_FLIGHT_POLL_SEC = 0.1


@dataclass(slots=True)
class _Reservation:
    """本次投递的占位：键 + **所有者 token**。

    释放与升级都以 token 为条件（`infrastructure/dedupe.py` 的头注写了为什么）——过期的旧
    主人不能删掉新主人的成功标记。
    """

    key: str
    owner: str
    command_id: UUID | None = None


#: 占位句柄：存储 + 占位本身。发送路径只在持有它时才允许改这个键。
_Held = tuple[DedupeStore, _Reservation]


_UNKNOWN = DeliveryResponse(
    accepted=False, delivered=False, deduplicated=False, outcome="UNKNOWN",
    error_code="DELIVERY_OUTCOME_UNKNOWN",
)


def _not_sent(code: str) -> DeliveryResponse:
    return DeliveryResponse(
        accepted=False, delivered=False, deduplicated=False, outcome="NOT_SENT", error_code=code,
    )


class _Interrupted(asyncio.CancelledError):
    """Cancellation with a known partial or complete receipt to persist before propagating."""

    def __init__(self, receipt: DeliveryResponse) -> None:
        super().__init__()
        self.receipt = receipt


class _Rejected(AppError):
    """Explicit rejection. Only this error allows releasing the dispatch reservation."""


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
    """Only authorized callers with an owned reservation may dispatch."""
    _require_gateway_tenant(body, gateway_tenant)
    await _check_receiver(body, console)
    key = _dedupe_key(body)
    fingerprint = _fingerprint(body)
    catalog = request.app.state.message_catalog
    try:
        owner = await dedupe.reserve(key, DELIVERY_IN_FLIGHT_TTL_SEC)
    except DedupeStoreError as exc:
        logger.warning("delivery_dedupe_unavailable error=%s", type(exc).__name__)
        _count_delivery("failed")
        outcome = _not_sent("DELIVERY_DEDUPE_UNAVAILABLE")
        return ok(catalog, _result(outcome))
    if owner is None:
        return await _replay(catalog, dedupe, body, fingerprint)
    held = (dedupe, _Reservation(key=key, owner=owner))
    renew = asyncio.create_task(_keep_placeholder(dedupe, key, owner))
    try:
        outcome = await _dispatch(
            registry, console, streams, body, resolver=resolver, held=held,
            catalog=catalog, settings_client=getattr(request.app.state, "settings_client", None),
            stream_wait_sec=stream_wait_sec,
        )
        if outcome.outcome == "NOT_SENT":
            if not await _release(held, body.delivery_key):
                outcome = _UNKNOWN
        else:
            await _remember(held, body.delivery_key, fingerprint, outcome)
    except _Rejected:
        await _release(held, body.delivery_key)
        _count_delivery("failed")
        raise
    finally:
        renew.cancel()
        with suppress(asyncio.CancelledError):
            await renew
    _count_delivery("accepted" if outcome.delivered else "failed")
    return ok(catalog, _result(outcome))


@router.post("/receipt")
async def delivery_receipt(
    body: DeliveryRequest,
    request: Request,
    dedupe: DedupeStoreDep,
    streams: DeliveryStreamsDep,
    console: ConsoleClientDep,
    gateway_tenant: GatewayTenantDep,
    _internal: InternalServiceDep,
) -> ApiResponse[Any]:
    """只核实原尝试，禁止取得发送占位或发布新命令。"""
    _require_gateway_tenant(body, gateway_tenant)
    if not body.target_key or not body.delivery_attempt_id or (body.delivery_epoch or 0) <= 0:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    try:
        record = await streams.delivery_receipt(body.tenant_id, body.delivery_key, body.target_key)
        outcome = await _confirm_receipt(body, record, dedupe, console)
    except (DeliveryStreamsError, DedupeStoreError, ValueError) as exc:
        logger.warning("delivery_receipt_unverified error=%s", type(exc).__name__)
        outcome = _UNKNOWN
    return ok(request.app.state.message_catalog, _result(outcome))


async def _confirm_receipt(
    body: DeliveryRequest, record: Mapping[str, str], dedupe: DedupeStore, console: ConsoleClientDep,
) -> DeliveryResponse:
    if (
        record.get("phase") != "final" or record.get("status") not in {"DELIVERED", "DEGRADED"}
        or record.get("dispatched") != "1" or record.get("blocking") != "1"
        or not record.get("delivery_owner")
        or record.get("delivery_epoch") != str(body.delivery_epoch)
        or record.get("delivery_attempt_id") != str(body.delivery_attempt_id)
        or record.get("ordered_fingerprint") != delivery_fingerprint(body)
    ):
        return _UNKNOWN
    command_id = UUID(record.get("delivery_command_id", ""))
    parts = json.loads(record.get("parts", ""))
    if not isinstance(parts, list) or (delivery_evidence(body)[0] and not parts):
        return _UNKNOWN
    outcome = _stream_envelope(body, {**record, "parts": parts})
    if not outcome.delivered:
        return _UNKNOWN
    await _check_receiver(body, console)
    key, fingerprint = _dedupe_key(body), _fingerprint(body)
    expected = _cached_result(_UNKNOWN, fingerprint, command_id)
    confirmed = _cached_result(outcome, fingerprint, command_id)
    if not await dedupe.confirm(key, expected, confirmed, DELIVERY_DEDUPE_TTL_SEC):
        return outcome if await dedupe.get_value(key) == confirmed else _UNKNOWN
    await _audit_delivery(
        console, body, outcome, route_key=record.get("route_key"), trace_id=current_trace_id() or "",
    )
    return outcome


async def _check_receiver(body: DeliveryRequest, console: ConsoleClientDep) -> None:
    if body.route.channel in OUTBOUND_CHANNELS and not await ConsoleDeliveryPermission(
        console
    ).may_deliver(
        body.route, tenant_id=body.tenant_id, agent_id=body.agent_id,
        platform_user_id=body.platform_user_id,
    ):
        _count_delivery("failed")
        raise AppError(ErrorCode.FORBIDDEN)


def _cached_result(outcome: DeliveryResponse, fingerprint: str, command_id: UUID | None) -> str:
    record = outcome.model_dump(mode="json", exclude={"duplicate", "deduplicated"})
    record["ordered_fingerprint"] = fingerprint
    if command_id is not None:
        record["command_id"] = str(command_id)
    return delivered_value(record)


async def _remember(
    held: _Held, delivery_key: str, fingerprint: str, outcome: DeliveryResponse
) -> None:
    dedupe, reservation = held
    value = _cached_result(outcome, fingerprint, reservation.command_id)
    try:
        if not await dedupe.mark(
            reservation.key, reservation.owner, value, DELIVERY_DEDUPE_TTL_SEC
        ):
            logger.warning("delivery_dedupe_mark_lost_ownership delivery_key=%s", delivery_key)
    except DedupeStoreError as exc:
        logger.warning("delivery_dedupe_mark_failed delivery_key=%s error=%s", delivery_key, exc)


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
    identity = {
        "endpoint": DELIVERY_ENDPOINT,
        "tenant_id": body.tenant_id,
        "delivery": delivery_fingerprint(body),
        "message_type": body.message.type,
        "task_id": str(body.task_id) if body.task_id else None,
        "agent_id": str(body.agent_id) if body.agent_id else None,
        "platform_user_id": str(body.platform_user_id) if body.platform_user_id else None,
        "artifact_ids": sorted(str(value) for value in body.artifact_ids),
    }
    return hashlib.sha256(canonical_json(identity).encode()).hexdigest()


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
    held: _Held,
    stream_wait_sec: float,
    catalog: MessageCatalog,
    settings_client: PlatformSettingsClient | None,
) -> DeliveryResponse:
    # Resolve the whole frozen message before sending any text, file or command.
    try:
        verified = await _verified_body(body, resolver)
    except ArtifactGoneError as exc:
        logger.warning("delivery_artifact_rejected delivery_key=%s", body.delivery_key)
        raise _Rejected(ErrorCode.COMMON_NOT_FOUND) from exc
    except ArtifactResolveError as exc:
        logger.warning("delivery_artifact_unavailable delivery_key=%s error=%s", body.delivery_key, exc)
        return _not_sent("DELIVERY_ARTIFACT_UNAVAILABLE")
    except asyncio.CancelledError:
        await _release(held, body.delivery_key)
        raise
    try:
        trace_id = current_trace_id() or ""
        if _uses_outbound_stream(registry, verified.route.channel):
            return await _deliver_via_stream(
                streams, console, verified, held=held, trace_id=trace_id,
                wait_sec=stream_wait_sec, catalog=catalog, settings_client=settings_client,
            )
        return await _send_audited(
            registry, console, verified, held=held, trace_id=trace_id,
            catalog=catalog, settings_client=settings_client,
        )
    except asyncio.CancelledError as exc:
        outcome = exc.receipt if isinstance(exc, _Interrupted) else _UNKNOWN
        await _remember(held, body.delivery_key, _fingerprint(body), outcome)
        raise


async def _deliver_via_stream(
    streams: DeliveryStreams,
    console: ConsoleClientDep,
    body: DeliveryRequest,
    *,
    held: _Held,
    trace_id: str,
    wait_sec: float,
    catalog: MessageCatalog,
    settings_client: PlatformSettingsClient | None,
) -> DeliveryResponse:
    """已核属的出站命令入队后只做有界等待，超时不宣称送达。"""
    command = await _build_command(body, catalog, settings_client)
    if not await _still_owned(held, body):
        return _UNKNOWN
    _, reservation = held
    reservation.command_id = command.command_id
    result = await _enqueue_and_wait(streams, command, wait_sec)
    if isinstance(result, DeliveryResponse):
        return result
    if result.get("code") == "IDEMPOTENCY_MISMATCH":
        raise _Rejected(ErrorCode.IDEMPOTENCY_MISMATCH)
    envelope = _stream_envelope(body, result)
    await _audit_delivery(
        console, body, envelope, route_key=result.get("route_key"), trace_id=trace_id,
    )
    return envelope


async def _still_owned(held: _Held, body: DeliveryRequest) -> bool:
    # No intervening I/O for plain text. Resolution and locale lookup may outlive a lease.
    message = body.message
    if not (message.attachments or message.artifact or message.type == "terminal"):
        return True
    dedupe, reservation = held
    try:
        if await dedupe.renew(reservation.key, reservation.owner, DELIVERY_IN_FLIGHT_TTL_SEC):
            return True
    except DedupeStoreError as exc:
        logger.warning("delivery_reservation_unavailable error=%s", type(exc).__name__)
    logger.warning("delivery_reservation_unproven key=%s", reservation.key)
    return False


async def _enqueue_and_wait(
    streams: DeliveryStreams, command: DeliveryCommand, wait_sec: float
) -> dict[str, Any] | DeliveryResponse:
    try:
        await streams.enqueue(command)
    except DeliveryStreamsError as exc:
        logger.warning("delivery_stream_enqueue_failed uncertain=%s error=%s", exc.uncertain, exc)
        if exc.uncertain:
            return _UNKNOWN
        return _not_sent("DELIVERY_STREAM_UNAVAILABLE")
    try:
        result = await streams.await_result(command.command_id, timeout_sec=wait_sec)
    except DeliveryStreamsError as exc:
        logger.warning("delivery_stream_result_failed error=%s", exc)
        return _UNKNOWN
    if result is None:
        logger.warning("delivery_stream_result_timeout delivery_key=%s", command.delivery_key)
        return _UNKNOWN
    return result


async def _render_message(
    message: DeliveryMessage,
    catalog: MessageCatalog,
    *,
    settings_client: PlatformSettingsClient | None,
    tenant_id: str,
) -> DeliveryMessage:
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
    return DeliveryCommand(
        command_id=uuid4(),
        channel=body.route.channel,
        tenant_id=body.tenant_id,
        bot_id=body.route.bot_id,
        run_id=run_id,
        message_id=body.message_id,
        external_conversation_id=body.route.external_conversation_id,
        external_user_id=body.route.external_user_id,
        kind=delivery_kind(body),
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


def _stream_envelope(body: DeliveryRequest, result: Mapping[str, object]) -> DeliveryResponse:
    status = result.get("status")
    code = result.get("code")
    if status == "UNKNOWN" and not result.get("parts") and not result.get("route_key"):
        return _UNKNOWN
    if not code and status in ("FAILED", "CANCELLED", "UNKNOWN"):
        code = status
    receipt = judge_receipt(
        body, status=status, parts=result.get("parts", []),
        code=code, fallback_url=result.get("fallback_url"),
    )
    if receipt.outcome == "DELIVERED":
        return receipt.model_copy(update={"outcome": None, "error_code": None})
    return receipt


async def _send_audited(
    registry: ChannelRegistry,
    console: ConsoleClientDep,
    body: DeliveryRequest,
    *,
    held: _Held,
    trace_id: str,
    catalog: MessageCatalog,
    settings_client: PlatformSettingsClient | None,
) -> DeliveryResponse:
    """Only a known pre-dispatch or standalone rejection may release the reservation."""
    try:
        adapter = registry.get(body.route.channel)
        message = await _render_message(
            body.message, catalog, settings_client=settings_client, tenant_id=body.tenant_id,
        )
        if not await _still_owned(held, body):
            return _UNKNOWN
        receipt = await _deliver(adapter, body, message)
    except _Interrupted as exc:
        await _audit_delivery(
            console, body, exc.receipt, route_key=_local_route(adapter, body), trace_id=trace_id,
        )
        raise
    except ChannelBotNotFound as exc:
        logger.warning("delivery_bot_not_found delivery_key=%s error=%s", body.delivery_key, exc)
        raise _Rejected(ErrorCode.BOT_NOT_FOUND) from exc
    except ArtifactDeliveryError as exc:
        logger.warning("delivery_artifact_failed delivery_key=%s code=%s", body.delivery_key, exc.code)
        receipt = judge_receipt(body, status="FAILED", parts=[], code=exc.code)
        await _audit_delivery(
            console, body, receipt, route_key=_local_route(adapter, body), trace_id=trace_id,
        )
        raise _Rejected(ErrorCode.ARTIFACT_DELIVERY_FAILED) from exc
    except (ChannelRegistryError, ChannelAdapterUnavailable) as exc:
        logger.warning("delivery_send_failed delivery_key=%s error=%s", body.delivery_key, exc)
        raise _Rejected(ErrorCode.COMMON_INTERNAL_ERROR) from exc
    except Exception as exc:
        logger.warning("delivery_send_error delivery_key=%s error=%s", body.delivery_key, type(exc).__name__)
        if not (body.message.artifact or body.message.attachments):
            raise _Rejected(ErrorCode.COMMON_INTERNAL_ERROR) from exc
        return _UNKNOWN
    if body.message.artifact or body.message.attachments:
        await _audit_delivery(
            console, body, receipt, route_key=_local_route(adapter, body), trace_id=trace_id,
        )
    return receipt


def _local_route(adapter: ChannelAdapter, body: DeliveryRequest) -> str | None:
    if not isinstance(adapter, OutboundArtifactDelivery):
        return None
    try:
        return adapter.route_key(body.route)
    except Exception as exc:
        logger.warning("delivery_route_lookup_failed error=%s", type(exc).__name__)
        return None


def _audit_problem(status: Literal["missing_route", "write_failed"], error: str = "") -> None:
    logger.warning("delivery_audit_%s error=%s", status, error)
    metrics.inc_counter(
        "im_background_delivery_audit_total", 1, {"status": status},
        help="Background delivery audit errors by status",
    )


def _artifacts(message: DeliveryMessage) -> Sequence[AttachmentRef]:
    return message.attachments or ((message.artifact,) if message.artifact else ())


async def _audit_delivery(
    console: ConsoleClientDep, body: DeliveryRequest, receipt: DeliveryResponse, *,
    route_key: object, trace_id: str,
) -> None:
    """Use the adapter's route and each original slot, including slots without an audit id."""
    artifacts = _artifacts(body.message)
    if not artifacts:
        return
    if not isinstance(route_key, str) or not route_key.strip() or len(route_key) > 256:
        _audit_problem("missing_route")
        return
    for part in receipt.parts:
        if part.kind != "ATTACHMENT":
            continue
        artifact_id = artifacts[part.ordinal - 1].artifact_id
        if artifact_id is None:
            continue
        try:
            await console.delivery_audit(
                ArtifactDeliveryAuditRequest(
                    artifact_id=artifact_id, channel=body.route.channel, route_key=route_key,
                    delivery_key=body.delivery_key, outcome=part.status,
                    reason_code=part.reason_code or "", trace_id=trace_id or None,
                ),
                body.tenant_id,
            )
        except asyncio.CancelledError as exc:
            _audit_problem("write_failed", type(exc).__name__)
            raise _Interrupted(receipt) from exc
        except Exception as exc:
            _audit_problem("write_failed", type(exc).__name__)


def _result(envelope: DeliveryResponse) -> dict[str, Any]:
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
    catalog: MessageCatalog, dedupe: DedupeStore, body: DeliveryRequest, fingerprint: str
) -> ApiResponse[Any]:
    key = _dedupe_key(body)
    deadline = time.monotonic() + DELIVERY_IN_FLIGHT_WAIT_SEC
    try:
        value = await dedupe.get_value(key)
        while value and value.startswith(IN_FLIGHT_PREFIX) and time.monotonic() < deadline:
            await asyncio.sleep(DELIVERY_IN_FLIGHT_POLL_SEC)
            value = await dedupe.get_value(key)
        record = parse_delivered(value)
        if not record or not is_delivery_fingerprint(record.get("ordered_fingerprint")):
            raise ValueError("missing or unverified ordered receipt")
        if record.pop("ordered_fingerprint") != fingerprint:
            raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
        record.pop("command_id", None)
        outcome = _stored_outcome(record, body)
    except (DedupeStoreError, ValueError) as exc:
        logger.warning("delivery_replay_unverified key=%s error=%s", key, type(exc).__name__)
        _count_delivery("failed")
        return ok(catalog, _result(_UNKNOWN))
    _count_delivery("deduplicated")
    return ok(catalog, {**_result(outcome), "duplicate": True, "deduplicated": True})


def _stored_outcome(record: dict[str, object], body: DeliveryRequest) -> DeliveryResponse:
    if record.keys() != {"accepted", "delivered", "outcome", "fallback_url", "error_code", "parts"}:
        raise ValueError("invalid delivery record")
    response = DeliveryResponse.model_validate(
        {**record, "parts": [], "deduplicated": True}, strict=True,
    )
    status = response.outcome or "DELIVERED"
    success = status in ("DELIVERED", "DEGRADED")
    if response.accepted != success or response.delivered != success or status == "NOT_SENT":
        raise ValueError("inconsistent delivery outcome")
    if status == "UNKNOWN" and record["parts"] == [] and response.fallback_url is None:
        return response
    receipt = judge_receipt(
        body, status=status, parts=record["parts"], code=response.error_code,
        fallback_url=response.fallback_url,
    )
    if receipt.outcome == "DELIVERED" and response.outcome is None:
        return receipt.model_copy(update={"outcome": None})
    return receipt


async def _verified_body(body: DeliveryRequest, resolver: ArtifactResolverPort) -> DeliveryRequest:
    """核对冻结身份并只使用 Runtime 返回的引用，保留原附件顺序。"""
    message = body.message
    if not message.artifact and not message.attachments:
        return body
    artifact = message.artifact
    if artifact is not None:
        artifact = await _resolve_attachment(artifact, resolver, body.tenant_id)
    attachments = [
        await _resolve_attachment(item, resolver, body.tenant_id) for item in message.attachments
    ]
    verified = message.model_copy(update={"artifact": artifact, "attachments": attachments})
    return body.model_copy(update={"message": verified})


async def _resolve_attachment(
    artifact: AttachmentRef, resolver: ArtifactResolverPort, tenant_id: str
) -> AttachmentRef:
    if artifact.artifact_id is None:
        raise ArtifactGoneError("artifact delivery requires artifact_id")
    resolved = await resolver.resolve(artifact.artifact_id, tenant_id=tenant_id)
    if (
        resolved.artifact_id != artifact.artifact_id
        or resolved.storage_key != artifact.storage_key
        or resolved.checksum != artifact.checksum
        or (artifact.version is not None and resolved.version != artifact.version)
    ):
        raise ArtifactGoneError("resolved artifact does not match the frozen reference")
    return resolved


async def _deliver(
    adapter: ChannelAdapter,
    body: DeliveryRequest,
    message: DeliveryMessage,
) -> DeliveryResponse:
    artifacts = _artifacts(message)
    if not artifacts:
        local = message.model_copy(update={"type": "text"}) if message.type == "question" else message
        await adapter.send(body.route, local)
        return DeliveryResponse(accepted=True, delivered=True, deduplicated=False)
    if not isinstance(adapter, OutboundArtifactDelivery):
        raise ArtifactDeliveryError("ARTIFACT_DELIVERY_FAILED")
    parts: list[DeliveryPart] = []
    if delivery_evidence(body)[1]:
        local_type = "terminal" if message.type == "terminal" else "text"
        await adapter.send(body.route, message.model_copy(update={"type": local_type, "attachments": []}))
        parts.append(DeliveryPart(kind="TEXT", ordinal=0, status="DELIVERED"))
    outcome = ArtifactDeliveryOutcome(outcome="DELIVERED")
    cancelled = None
    for index, artifact in enumerate(artifacts, start=1):
        try:
            result = await _send_file(adapter, body, artifact)
        except asyncio.CancelledError as exc:
            cancelled = exc
            result = ArtifactDeliveryOutcome(outcome="UNKNOWN", reason_code="DELIVERY_OUTCOME_UNKNOWN")
        parts.append(DeliveryPart(
            kind="ATTACHMENT", ordinal=index, status=result.outcome, reason_code=result.reason_code or None,
        ))
        if result.outcome not in ("DELIVERED", "DEGRADED"):
            parts.extend(cancelled_attachments(len(artifacts), index + 1))
            outcome = ArtifactDeliveryOutcome(
                outcome=result.outcome, reason_code=result.reason_code, fallback_url=outcome.fallback_url,
            )
            break
        if result.outcome == "DEGRADED" and outcome.outcome == "DELIVERED":
            outcome = result
    receipt = judge_receipt(
        body, status=outcome.outcome, parts=parts, code=outcome.reason_code,
        fallback_url=outcome.fallback_url,
    )
    if cancelled:
        raise _Interrupted(receipt) from cancelled
    if receipt.outcome == "DELIVERED" and message.attachments:
        return receipt.model_copy(update={"outcome": None})
    return receipt


async def _send_file(
    adapter: OutboundArtifactDelivery, body: DeliveryRequest, artifact: AttachmentRef,
) -> ArtifactDeliveryOutcome:
    try:
        return await adapter.deliver_artifact(
            body.route, artifact, tenant_id=body.tenant_id,
            run_id=body.run_id, file_only=body.file_only,
        )
    except ArtifactDeliveryError as exc:
        if not body.message.attachments:
            raise
        return ArtifactDeliveryOutcome(outcome="FAILED", reason_code=exc.code)
    except (ChannelBotNotFound, ChannelRegistryError, ChannelAdapterUnavailable):
        if not body.message.attachments:
            raise
        return ArtifactDeliveryOutcome(outcome="FAILED", reason_code="ARTIFACT_DELIVERY_FAILED")
    except Exception as exc:
        logger.warning("delivery_artifact_unconfirmed error=%s", type(exc).__name__)
        return ArtifactDeliveryOutcome(outcome="UNKNOWN", reason_code="DELIVERY_OUTCOME_UNKNOWN")


async def _release(held: _Held, delivery_key: str) -> bool:
    """Only an acknowledged owner-checked deletion permits a NOT_SENT retry."""
    dedupe, reservation = held
    try:
        if await dedupe.release(reservation.key, reservation.owner):
            return True
        logger.warning("delivery_dedupe_release_lost_ownership delivery_key=%s", delivery_key)
    except DedupeStoreError as exc:
        logger.warning("delivery_dedupe_release_failed delivery_key=%s error=%s", delivery_key, exc)
    return False
