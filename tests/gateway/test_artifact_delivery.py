"""[TASK-006] 出站产物交付（E-06）：网关交付端点的**产物形态**与渠道侧失败注入。

网关不持库、也不认渠道的发送体：它只问适配器「你能不能把这个产物发出去」（**可选出站能力**），
由适配器决定直发还是降级为取件链接。本文件先钉住**分发与失败语义**这一层；
「失败 → 重试成功 → 审计同一行转 DELIVERED → 用户恰好收到一次」的完整链路在 E-06 收口时补齐。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fakes import FakeConsoleClient
from httpx import ASGITransport, AsyncClient
from muad_contracts import AttachmentRef, ChannelResolveResponse, DeliveryRouteInput
from muad_im_gateway.api.deps import (
    get_artifact_resolver,
    get_console_client,
    get_dedupe_store,
    get_delivery_stream_wait_sec,
    get_delivery_streams,
    get_gateway_tenant,
    get_registry,
)
from muad_im_gateway.channels.base import (
    ARTIFACT_DEGRADED,
    ARTIFACT_DELIVERED,
    ArtifactDeliveryError,
    ArtifactDeliveryOutcome,
    ChannelRegistry,
)
from muad_im_gateway.channels.fake import FakeChannelAdapter
from muad_im_gateway.infrastructure.artifact_resolver import (
    ArtifactGoneError,
    ArtifactResolveError,
)
from muad_im_gateway.infrastructure.dedupe import InMemoryDedupeStore
from muad_im_gateway.main import app

from tests.internal_service import TOKEN as INTERNAL_TOKEN
from tests.internal_service import internal_service_token  # noqa: F401  (fixture 注册)


class _StubStreams:
    """本地适配器路径的占位：本文件不测 Stream 分支（见 test_delivery_stream.py）。"""

    async def enqueue(self, command):  # type: ignore[no-untyped-def]
        raise AssertionError("local adapter path must not enqueue")

    async def await_result(self, command_id, *, timeout_sec):  # type: ignore[no-untyped-def]
        raise AssertionError("local adapter path must not await results")

    async def aclose(self) -> None:
        return None


DELIVERIES_URL = "/internal/deliveries"
ROUTE = {"channel": "WECOM", "bot_id": "bot-1", "external_user_id": "ext-1"}
GATEWAY_TENANT = "tenant-1"
SERVICE_HEADERS = {"X-Internal-Service": INTERNAL_TOKEN}


class _ArtifactAdapter(FakeChannelAdapter):
    """实现了**可选出站能力**的适配器：记录收到的引用，按脚本返回结局。"""

    def __init__(self, outcome: ArtifactDeliveryOutcome) -> None:
        super().__init__()
        self.outcome = outcome
        self.received: list[tuple[DeliveryRouteInput, AttachmentRef, str | None, bool]] = []

    def route_key(self, route: DeliveryRouteInput) -> str:
        return f"{route.bot_id}:{route.external_user_id}"

    async def deliver_artifact(
        self,
        route: DeliveryRouteInput,
        artifact: AttachmentRef,
        *,
        tenant_id: str,
        run_id: str | None = None,
        file_only: bool = False,
    ) -> ArtifactDeliveryOutcome:
        self.received.append((route, artifact, run_id, file_only))
        return self.outcome


class _FailingArtifactAdapter(FakeChannelAdapter):
    """渠道侧发不出去（含上传失败）：**必须翻译成渠道中立的 `ArtifactDeliveryError`**。"""

    def route_key(self, route: DeliveryRouteInput) -> str:
        return f"{route.bot_id}:{route.external_user_id}"

    async def deliver_artifact(
        self,
        route: DeliveryRouteInput,
        artifact: AttachmentRef,
        *,
        tenant_id: str,
        run_id: str | None = None,
        file_only: bool = False,
    ) -> ArtifactDeliveryOutcome:
        raise ArtifactDeliveryError("ARTIFACT_DELIVERY_FAILED")


class _ArtifactResolver:
    """产物解析替身：`artifact_id` → **权威引用**（存储键由它给出，调用方声明只用来比对）。"""

    def __init__(self, *, missing: set[uuid.UUID] | None = None) -> None:
        self._missing = missing or set()
        self.calls: list[tuple[uuid.UUID, str]] = []

    async def resolve(self, artifact_id: uuid.UUID, *, tenant_id: str) -> AttachmentRef:
        self.calls.append((artifact_id, tenant_id))
        if artifact_id in self._missing:
            raise ArtifactGoneError(str(artifact_id))
        return _artifact(artifact_id)

    async def aclose(self) -> None:
        return None


@asynccontextmanager
async def _client(
    adapter: FakeChannelAdapter,
    dedupe: InMemoryDedupeStore | None = None,
    console: FakeConsoleClient | None = None,
    resolver: _ArtifactResolver | None = None,
    tenant: str = GATEWAY_TENANT,
) -> AsyncIterator[AsyncClient]:
    registry = ChannelRegistry()
    registry.register(adapter)
    app.dependency_overrides[get_registry] = lambda: registry
    # 不传 `dedupe` 时**每个请求**各拿一个新 store（这些用例比的是分发与审计，不是去重）
    app.dependency_overrides[get_dedupe_store] = lambda: dedupe or InMemoryDedupeStore()
    app.dependency_overrides[get_delivery_streams] = lambda: _StubStreams()
    app.dependency_overrides[get_delivery_stream_wait_sec] = lambda: 0.05
    console = console or FakeConsoleClient()
    console.resolve_response = ChannelResolveResponse(
        bound=True,
        entry_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        platform_user_id=uuid.uuid4(),
        authorized=True,
    )
    app.dependency_overrides[get_console_client] = lambda: console
    app.dependency_overrides[get_gateway_tenant] = lambda: tenant
    app.dependency_overrides[get_artifact_resolver] = lambda: resolver or _ArtifactResolver()
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(
            transport=transport, base_url="http://test", headers=SERVICE_HEADERS
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _artifact(artifact_id: uuid.UUID) -> AttachmentRef:
    return AttachmentRef(
        storage_key=f"outbound/run-1/{artifact_id}/v1",
        kind="DOCUMENT",
        media_type="text/markdown",
        size=12,
        filename="汇总.md",
        checksum="sha256:" + "0" * 64,
        artifact_id=artifact_id,
    )


def _body(
    artifact_id: uuid.UUID,
    *,
    run_id: uuid.UUID | None = None,
    storage_key: str | None = None,
) -> dict[str, Any]:
    artifact = _artifact(artifact_id)
    if storage_key is not None:
        artifact = artifact.model_copy(update={"storage_key": storage_key})
    return {
        "tenant_id": "tenant-1",
        "delivery_key": f"run:{run_id or uuid.uuid4()}:{artifact_id}",
        "route": ROUTE,
        "message": {"type": "artifact", "artifact": artifact.model_dump(mode="json")},
    }


async def test_file_only_is_forwarded_to_the_channel_adapter() -> None:
    artifact_id = uuid.uuid4()
    adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))
    body = {**_body(artifact_id), "file_only": True}

    async with _client(adapter) as client:
        response = await client.post(DELIVERIES_URL, json=body)

    assert response.status_code == 200, response.text
    assert adapter.received[0][3] is True


async def test_a_storage_key_that_is_not_the_artifacts_is_refused() -> None:
    """**调用方不能自己指定存储键**（2026-10-06 加固）。

    此前网关完全相信请求体里的 `storage_key` 并按它直读共享存储：实测不带任何凭据、声明一个
    受害租户的键，文件就被上传给了用户。现在存储键只有一个权威来源——按 `artifact_id` 在本租户
    内解析；调用方声明的那份只用来**比对**，不一致即拒（也不泄露产物是否存在）。
    """
    artifact_id = uuid.uuid4()
    resolver = _ArtifactResolver()
    adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))
    body = _body(artifact_id, storage_key="attacker-tenant/private/report.txt")

    async with _client(adapter, resolver=resolver) as client:
        response = await client.post(DELIVERIES_URL, json=body)

    assert response.status_code == 404, response.text
    assert response.json()["code"] == "COMMON_NOT_FOUND"
    assert resolver.calls == [(artifact_id, "tenant-1")], "必须先按 artifact_id 解析"
    assert adapter.received == [], "键对不上时一个字节都不该发出去"


async def test_an_artifact_that_does_not_resolve_is_refused() -> None:
    """解析不到（不存在 / 跨租户 / 已删）⇒ 拒绝，且**不发**。"""
    artifact_id = uuid.uuid4()
    adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))

    async with _client(adapter, resolver=_ArtifactResolver(missing={artifact_id})) as client:
        response = await client.post(DELIVERIES_URL, json=_body(artifact_id))

    assert response.status_code == 404, response.text
    assert adapter.received == []


async def test_the_resolved_reference_is_what_gets_delivered() -> None:
    """往下走的是**解析出来的**引用：存储键/类型/文件名不再是调用方说了算。"""
    artifact_id = uuid.uuid4()
    adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))

    async with _client(adapter) as client:
        response = await client.post(DELIVERIES_URL, json=_body(artifact_id))

    assert response.status_code == 200, response.text
    delivered = adapter.received[0][1]
    assert delivered.storage_key == _artifact(artifact_id).storage_key
    assert delivered.artifact_id == artifact_id


async def test_artifact_message_goes_through_the_optional_capability() -> None:
    """产物形态**不走文本 send**，而是交给适配器的可选出站能力，并把结局回传调用方。"""
    artifact_id = uuid.uuid4()
    run_id = uuid.uuid4()
    adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))

    async with _client(adapter) as client:
        response = await client.post(DELIVERIES_URL, json=_body(artifact_id, run_id=run_id))

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["outcome"] == ARTIFACT_DELIVERED
    assert data["fallback_url"] is None
    assert not adapter.sent, "产物形态不得退化成一段文本"

    assert len(adapter.received) == 1
    _route, reference, received_run_id, _file_only = adapter.received[0]
    assert reference.artifact_id == artifact_id, "适配器必须拿到 artifact_id：降级直链要它来拼"
    assert reference.source_channel is None, "出站方向没有「来源渠道」这个概念"
    assert received_run_id == str(run_id), (
        "交付键里的 Run 必须传给适配器：同路由可能有多条入站消息，"
        "少了它产物会回到「本会话最新回调」而不是起这个 Run 的那条"
    )


async def test_degraded_delivery_is_reported_as_delivered_with_the_link() -> None:
    """降级**不是失败**：用户确实收到了东西（取件链接）。当失败报会让模型对用户说谎。"""
    artifact_id = uuid.uuid4()
    link = "https://console.invalid/api/v1/artifacts/x/content?token=t"
    adapter = _ArtifactAdapter(
        ArtifactDeliveryOutcome(
            outcome=ARTIFACT_DEGRADED, fallback_url=link, reason_code="UNSUPPORTED_MEDIA"
        )
    )

    async with _client(adapter) as client:
        response = await client.post(DELIVERIES_URL, json=_body(artifact_id))

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["delivered"] is True, "降级时用户确实收到了取件链接，不得当失败"
    assert data["outcome"] == ARTIFACT_DEGRADED
    assert data["fallback_url"] == link, "链接要回传给模型，它得转达给用户"


async def test_degraded_delivery_is_audited_as_degraded_not_delivered() -> None:
    """降级的审计结局是 `DEGRADED`，**不是** `DELIVERED`。

    两者都是"用户收到了东西"，但形态不同——记成 `DELIVERED` 之后，运维从审计里再也看不出
    这个用户拿到的是文件还是链接。这条断言把"审计说的"和"用户实际收到的"钉在一起。
    """
    adapter = _ArtifactAdapter(
        ArtifactDeliveryOutcome(outcome=ARTIFACT_DEGRADED, fallback_url="https://console.invalid/x")
    )
    console = FakeConsoleClient()

    async with _client(adapter, console=console) as client:
        await client.post(DELIVERIES_URL, json=_body(uuid.uuid4()))

    request, _tenant = console.delivery_audit_calls[0]
    assert request.outcome == ARTIFACT_DEGRADED


async def test_adapter_without_the_capability_fails_explicitly() -> None:
    """没实现可选出站能力 = 本通道不会发产物 ⇒ **显式失败**，绝不悄悄退化成一段文字。"""
    adapter = FakeChannelAdapter()

    async with _client(adapter) as client:
        response = await client.post(DELIVERIES_URL, json=_body(uuid.uuid4()))

    assert response.status_code == 502, response.text
    assert response.json()["code"] == "ARTIFACT_DELIVERY_FAILED"
    assert not adapter.sent, "不得把产物当文本发出去 —— 那会让用户以为文件发了"


async def test_channel_side_failure_releases_the_placeholder_so_a_retry_can_send() -> None:
    """渠道失败必须**释放占位**，否则重试被占位挡住 —— 那是 E-06 重试链的前提。"""
    artifact_id = uuid.uuid4()
    body = _body(artifact_id)
    dedupe = InMemoryDedupeStore()

    async with _client(_FailingArtifactAdapter(), dedupe) as client:
        first = await client.post(DELIVERIES_URL, json=body)
    assert first.status_code == 502, first.text
    assert first.json()["code"] == "ARTIFACT_DELIVERY_FAILED"

    # 同一个 delivery_key 重试：占位若没释放，这里会被判成"在处理中"而拿不到 200
    ok_adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))
    async with _client(ok_adapter, dedupe) as client:
        second = await client.post(DELIVERIES_URL, json=body)

    assert second.status_code == 200, second.text
    assert len(ok_adapter.received) == 1, "重试必须真的再发一次"


# --------------------------------------------------------------------- 交付审计


async def test_successful_delivery_writes_one_audit_row() -> None:
    """交付成功 → 审计落一行 `DELIVERED`，且带上**适配器产出的 route_key**。

    `route_key` 必须是适配器给的：应用层自己拼 `{bot_id}:{user}` 就是把渠道形状写进了
    应用层（RULE-im-002），接 web chat 时那一列会当场填不出真值。
    """
    artifact_id = uuid.uuid4()
    adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))
    console = FakeConsoleClient()

    async with _client(adapter, console=console) as client:
        response = await client.post(DELIVERIES_URL, json=_body(artifact_id))

    assert response.status_code == 200, response.text
    assert len(console.delivery_audit_calls) == 1
    request, tenant_id = console.delivery_audit_calls[0]
    assert request.artifact_id == artifact_id
    assert request.outcome == "DELIVERED"
    assert request.channel == "WECOM"
    assert request.route_key == "bot-1:ext-1", "route_key 由适配器产出"
    assert tenant_id == "tenant-1", "租户随请求走，不靠请求头"


async def test_failed_delivery_is_audited_as_failed_with_a_reason_code() -> None:
    """交付失败 → 审计落 `FAILED` + 原因码。**这正是 E-06 要的那一行。**"""
    artifact_id = uuid.uuid4()
    console = FakeConsoleClient()

    async with _client(_FailingArtifactAdapter(), console=console) as client:
        response = await client.post(DELIVERIES_URL, json=_body(artifact_id))

    assert response.status_code == 502, response.text
    assert len(console.delivery_audit_calls) == 1
    request, _tenant = console.delivery_audit_calls[0]
    assert request.outcome == "FAILED"
    assert request.reason_code == "ARTIFACT_DELIVERY_FAILED"


async def test_audit_write_failure_does_not_undo_a_completed_delivery() -> None:
    """审计写不进去**不阻断**已完成的交付：东西已经到用户手里了，为一条记录去回滚送达是把事做反了。

    但调用方仍拿到真实结局（200 + DELIVERED）——审计是**留痕**，不是交付的前置条件。
    """
    from muad_api import AppError, ErrorCode

    artifact_id = uuid.uuid4()
    console = FakeConsoleClient()
    console.delivery_audit_error = AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))

    async with _client(adapter, console=console) as client:
        response = await client.post(DELIVERIES_URL, json=_body(artifact_id))

    assert response.status_code == 200, response.text
    assert response.json()["data"]["outcome"] == ARTIFACT_DELIVERED
    assert len(adapter.received) == 1, "交付本身真的发生了"


# --------------------------------------------------------------------- E-06 收口


async def test_e06_failed_delivery_then_retry_succeeds_and_the_user_gets_it_once() -> None:
    """E-06 主链：**首次失败 → 显式报失败 + 审计 FAILED → 同幂等键重试 → 用户恰好收到一次**。

    真实边界：真实 HTTP（网关交付端点）+ **渠道侧失败注入**（同一个假适配器先抛后成）。
    审计那条线的「同一行」由 partial unique `(tenant_id, artifact_id, route_key)` 在
    console 侧承载——**那半条在 E-04 里打真实 PG 验过**（`tests/console_channel/
    test_artifact_delivery_audit.py`），这里断言的是**网关确实对同一个目标发了两次审计**
    （两次的 `artifact_id` + `route_key` 完全相同 ⇒ 落到同一行的前提成立），且第二次是 DELIVERED。
    """
    artifact_id = uuid.uuid4()
    body = _body(artifact_id)
    dedupe = InMemoryDedupeStore()

    # ① 渠道侧失败：显式失败 + 审计 FAILED
    console = FakeConsoleClient()
    async with _client(_FailingArtifactAdapter(), dedupe, console) as client:
        first = await client.post(DELIVERIES_URL, json=body)
    assert first.status_code == 502, first.text
    assert first.json()["code"] == "ARTIFACT_DELIVERY_FAILED"
    (failed_audit, tenant_id) = console.delivery_audit_calls[0]
    assert failed_audit.outcome == "FAILED"
    assert failed_audit.artifact_id == artifact_id
    assert len(console.delivery_audit_calls) == 1, "失败恰好一条审计"

    # ② 同一 delivery_key 重试：换成能发出去的适配器 ⇒ 成功 + 审计 DELIVERED
    retry_console = FakeConsoleClient()
    adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))
    async with _client(adapter, dedupe, retry_console) as client:
        second = await client.post(DELIVERIES_URL, json=body)
    assert second.status_code == 200, second.text
    assert second.json()["data"]["outcome"] == ARTIFACT_DELIVERED
    (ok_audit, _tenant) = retry_console.delivery_audit_calls[0]
    assert ok_audit.outcome == "DELIVERED"
    assert ok_audit.artifact_id == failed_audit.artifact_id, "必须是同一个目标"
    assert ok_audit.route_key == failed_audit.route_key, "路由也必须相同，否则会落成两行"
    assert tenant_id == _tenant

    # ③ 用户恰好收到一次：失败那次**没有**发出去，重试发了且只发了一次
    assert len(adapter.received) == 1


async def test_replay_returns_the_first_delivery_outcome_and_fallback_link() -> None:
    """重放必须回放**首次的业务结果**（含降级链接）。

    降级链接只在那一次响应里出现过：调用方没收到响应时重放，它必须还能拿到"用户实际收到了
    什么"。此前重放固定回四个布尔字段，`outcome` 与 `fallback_url` 直接消失——首投响应一丢，
    那条链接就永远查不到了（实测：首投 `DEGRADED` + URL，重放两者皆 null）。
    """
    artifact_id = uuid.uuid4()
    link = "https://console.invalid/api/v1/artifacts/x/content?token=t"
    adapter = _ArtifactAdapter(
        ArtifactDeliveryOutcome(outcome=ARTIFACT_DEGRADED, fallback_url=link)
    )
    body = _body(artifact_id)

    async with _client(adapter, dedupe=InMemoryDedupeStore()) as client:
        first = (await client.post(DELIVERIES_URL, json=body)).json()["data"]
        replay = (await client.post(DELIVERIES_URL, json=body)).json()["data"]

    assert (first["outcome"], first["fallback_url"]) == (ARTIFACT_DEGRADED, link)
    assert replay["deduplicated"] is True
    assert (replay["outcome"], replay["fallback_url"]) == (ARTIFACT_DEGRADED, link)
    assert len(adapter.received) == 1, "重放不得再发一次"


async def test_the_same_key_with_a_different_request_is_not_reported_as_success() -> None:
    """同 `delivery_key` 换请求体 ⇒ `IDEMPOTENCY_MISMATCH`，不能拿上一次的成功冒充这一次。"""
    artifact_id = uuid.uuid4()
    adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))
    body = _body(artifact_id)
    other_route = {**body, "route": {**ROUTE, "external_user_id": "ext-2"}}

    async with _client(adapter, dedupe=InMemoryDedupeStore()) as client:
        first = await client.post(DELIVERIES_URL, json=body)
        mismatched = await client.post(DELIVERIES_URL, json=other_route)

    assert first.status_code == 200, first.text
    assert mismatched.status_code == 409, mismatched.text
    assert mismatched.json()["code"] == "IDEMPOTENCY_MISMATCH"
    assert len(adapter.received) == 1


async def test_a_completed_delivery_survives_a_late_release_from_an_expired_holder() -> None:
    """成功标记不会被过期的旧占位删掉（端点级；存储级的证明在 `test_dedupe` / `test_delivery_api`）。"""
    artifact_id = uuid.uuid4()
    adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))
    dedupe = InMemoryDedupeStore()
    body = _body(artifact_id)

    async with _client(adapter, dedupe=dedupe) as client:
        first = await client.post(DELIVERIES_URL, json=body)
        assert first.status_code == 200, first.text
        # 另一个"旧主人"（占位早已不存在）尝试清理同一个键：必须落空
        assert await dedupe.release(f"muad:delivery:dedupe:{body['delivery_key']}", "ghost") is False
        replay = await client.post(DELIVERIES_URL, json=body)

    assert replay.json()["data"]["deduplicated"] is True


@pytest.mark.parametrize("failed_part", [1, 2])
async def test_local_attachment_resolution_precedes_text_and_all_file_sends(failed_part: int) -> None:
    ids = [uuid.uuid4() for _ in range(3)]

    class Interrupted(_ArtifactResolver):
        async def resolve(self, artifact_id: uuid.UUID, *, tenant_id: str) -> AttachmentRef:
            result = await super().resolve(artifact_id, tenant_id=tenant_id)
            if len(self.calls) == failed_part:
                raise ArtifactResolveError("http_503")
            return result

    body = _body(ids[0])
    body["delivery_key"] = f"run:{uuid.uuid4()}:message:{uuid.uuid4()}"
    body["message"] = {
        "type": "message",
        "text": "result",
        "attachments": [_artifact(item).model_dump(mode="json") for item in ids],
    }
    adapter = _ArtifactAdapter(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))
    store, console, resolver = InMemoryDedupeStore(), FakeConsoleClient(), Interrupted()
    async with _client(adapter, store, console, resolver) as client:
        first = await client.post(DELIVERIES_URL, json=body)
        assert first.status_code == 200 and first.json()["data"]["outcome"] == "NOT_SENT"
        assert not adapter.sent and not adapter.received and not console.delivery_audit_calls
        assert not await store.exists(f"muad:delivery:dedupe:{body['delivery_key']}")
        assert (await client.post(DELIVERIES_URL, json=body)).json()["data"]["delivered"]
        assert (await client.post(DELIVERIES_URL, json=body)).json()["data"]["deduplicated"]
    assert resolver.calls == [(item, GATEWAY_TENANT) for item in ids[:failed_part] + ids]
    assert len(adapter.sent) == 1
    assert [item[1].artifact_id for item in adapter.received] == ids


@pytest.mark.parametrize("error", [TimeoutError, ArtifactResolveError])
async def test_local_attachment_lost_ack_is_never_a_preflight_retry(error: type[Exception]) -> None:
    class LostAck(_ArtifactAdapter):
        async def deliver_artifact(
            self,
            route: DeliveryRouteInput,
            artifact: AttachmentRef,
            *,
            tenant_id: str,
            run_id: str | None = None,
            file_only: bool = False,
        ) -> ArtifactDeliveryOutcome:
            await super().deliver_artifact(
                route, artifact, tenant_id=tenant_id, run_id=run_id, file_only=file_only
            )
            raise error("lost after send")

    adapter = LostAck(ArtifactDeliveryOutcome(outcome=ARTIFACT_DELIVERED))
    body = _body(uuid.uuid4())
    async with _client(adapter, InMemoryDedupeStore()) as client:
        first = await client.post(DELIVERIES_URL, json=body)
        replay = await client.post(DELIVERIES_URL, json=body)
    assert first.status_code == replay.status_code == 200
    assert first.json()["data"]["outcome"] == replay.json()["data"]["outcome"] == "UNKNOWN"
    assert replay.json()["data"]["deduplicated"] and len(adapter.received) == 1


@pytest.mark.parametrize(
    ("failure", "at", "status"),
    [("rejected", 1, "FAILED"), ("rejected", 2, "FAILED"),
     ("timeout", 2, "UNKNOWN"), ("failed_result", 2, "FAILED")],
)
async def test_local_failure_after_text_preserves_delivered_parts_and_stops(
    failure: str, at: int, status: str
) -> None:
    ids = [uuid.uuid4() for _ in range(3)]
    attempts: list[uuid.UUID | None] = []

    class Interrupted(_ArtifactAdapter):
        async def deliver_artifact(
            self, route: DeliveryRouteInput, artifact: AttachmentRef, *, tenant_id: str,
            run_id: str | None = None, file_only: bool = False,
        ) -> ArtifactDeliveryOutcome:
            attempts.append(artifact.artifact_id)
            if len(attempts) == at:
                if failure == "timeout":
                    raise TimeoutError("ack lost")
                if failure == "rejected":
                    raise ArtifactDeliveryError("ARTIFACT_TOO_SMALL")
                return ArtifactDeliveryOutcome(outcome="FAILED", reason_code="BAD_MEDIA")
            return await super().deliver_artifact(
                route, artifact, tenant_id=tenant_id, run_id=run_id, file_only=file_only,
            )

    body = _body(ids[0])
    body["delivery_key"] = f"run:{uuid.uuid4()}:message:{uuid.uuid4()}"
    body["message"] = {
        "type": "message", "text": "result",
        "attachments": [_artifact(item).model_dump(mode="json") for item in ids],
    }
    console, store = FakeConsoleClient(), InMemoryDedupeStore()
    adapter = Interrupted(ArtifactDeliveryOutcome(outcome="DELIVERED"))
    async with _client(adapter, store, console) as client:
        response = await client.post(DELIVERIES_URL, json=body)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        replay = (await client.post(DELIVERIES_URL, json=body)).json()["data"]
    expected = ["DELIVERED"] * (at - 1) + [status] + ["CANCELLED"] * (len(ids) - at)
    assert data["outcome"] == status and not data["delivered"]
    assert [item["status"] for item in data["parts"]] == ["DELIVERED", *expected]
    assert replay["deduplicated"] and replay["parts"] == data["parts"]
    assert [(item.artifact_id, item.outcome) for item, _ in console.delivery_audit_calls] == list(
        zip(ids, expected, strict=True)
    )
    assert attempts == ids[:at] and len(adapter.sent) == 1


@pytest.mark.parametrize("error", ["missing_route", "write_failed"])
async def test_route_and_audit_faults_cannot_undo_or_repeat_a_send(
    error: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from muad_api import metrics
    from muad_contracts import ArtifactDeliveryAuditRequest

    class BadRoute(_ArtifactAdapter):
        def route_key(self, route: DeliveryRouteInput) -> str:
            raise RuntimeError("adapter unavailable after sending")

    class BadAudit(FakeConsoleClient):
        async def delivery_audit(self, request: ArtifactDeliveryAuditRequest, tenant_id: str) -> None:
            await super().delivery_audit(request, tenant_id)
            raise TimeoutError("lost audit ack")

    monkeypatch.setattr(metrics, "REGISTRY", metrics.MetricsRegistry())
    adapter_type = BadRoute if error == "missing_route" else _ArtifactAdapter
    adapter = adapter_type(ArtifactDeliveryOutcome(outcome="DELIVERED"))
    body, console = _body(uuid.uuid4()), BadAudit()
    async with _client(adapter, InMemoryDedupeStore(), console) as client:
        first = (await client.post(DELIVERIES_URL, json=body)).json()["data"]
        replay = (await client.post(DELIVERIES_URL, json=body)).json()["data"]
    assert first["delivered"] and replay["deduplicated"] and replay["delivered"]
    assert len(adapter.received) == 1 and len(console.delivery_audit_calls) == int(error == "write_failed")
    assert f"delivery_audit_{error}" in caplog.text
    assert f'im_background_delivery_audit_total{{status="{error}"}} 1' in metrics.render_metrics()
