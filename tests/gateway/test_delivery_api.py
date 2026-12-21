from __future__ import annotations

import asyncio
import json
import socket
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import uvicorn
from fakes import FakeConsoleClient
from httpx import ASGITransport, AsyncClient
from muad_agent_runtime.infrastructure.gateway_delivery_client import GatewayDeliveryClient
from muad_contracts import (
    AttachmentRef,
    BotSnapshotItem,
    ChannelResolveResponse,
    DeliveryRequest,
    DeliveryResponse,
)
from muad_contracts.im import DeliveryKind
from muad_im_connector.channels.wecom.adapter import ConnectionState, WeComAdapter
from muad_im_gateway.api.delivery import _build_command, _dedupe_key
from muad_im_gateway.api.deps import (
    get_artifact_resolver,
    get_console_client,
    get_dedupe_store,
    get_delivery_stream_wait_sec,
    get_delivery_streams,
    get_gateway_tenant,
    get_registry,
)
from muad_im_gateway.channels.base import ChannelAdapterUnavailable, ChannelRegistry
from muad_im_gateway.channels.fake import FakeChannelAdapter
from muad_im_gateway.infrastructure.dedupe import (
    DedupeStore,
    DedupeStoreError,
    InMemoryDedupeStore,
    NullDedupeStore,
    delivered_value,
    parse_delivered,
)
from muad_im_gateway.main import app
from sqlalchemy import select

from tests.e2e.wecom_probe_app import WeComProbe, frame_text
from tests.internal_service import TOKEN as INTERNAL_TOKEN
from tests.internal_service import internal_service_token  # noqa: F401  (fixture 注册)

GATEWAY_TENANT = "tenant-1"
#: E-05 的固定接收者身份：路由、执行与交付前复核必须指向同一个人。
E05_PLATFORM_USER = uuid.UUID("11111111-1111-1111-1111-111111111111")
E05_AGENT = uuid.UUID("22222222-2222-2222-2222-222222222222")
#: 每个投递请求都要带服务身份：`/internal/deliveries` 与 resolve-credentials 同门控（2026-10-06）。
SERVICE_HEADERS = {"X-Internal-Service": INTERNAL_TOKEN}


def _authorized_resolve() -> ChannelResolveResponse:
    """交付前的接收权限复核：默认已授权（未绑定用例单独覆盖拒绝路径）。"""
    return ChannelResolveResponse(
        bound=True,
        entry_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        platform_user_id=uuid.uuid4(),
        authorized=True,
    )


class _FakeResolver:
    """产物解析替身：按 `artifact_id` 给出**权威引用**（调用方声明只用来比对）。"""

    def __init__(self, ref: AttachmentRef | None = None, error: Exception | None = None) -> None:
        self._ref = ref
        self._error = error

    async def resolve(self, artifact_id: uuid.UUID, *, tenant_id: str) -> AttachmentRef:
        if self._error is not None:
            raise self._error
        assert self._ref is not None, "文本投递不该走到产物解析"
        return self._ref

    async def aclose(self) -> None:
        return None


class _FailingAdapter(FakeChannelAdapter):
    async def send(self, route, message) -> None:  # type: ignore[no-untyped-def]
        raise ChannelAdapterUnavailable("sdk missing")


class _RecordingDeliveryClient(GatewayDeliveryClient):
    """记下 Worker 真正发出去的那份请求体，供测试逐字节重放（指纹比对需要同一份请求）。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.last_body: dict[str, Any] | None = None

    async def deliver(self, request: Any) -> Any:
        self.last_body = request.model_dump(mode="json")
        return await super().deliver(request)


class FakeDeliveryStreams:
    """出站命令 Stream 的替身：记录入队命令并给出可配置的 Connector 结果。"""

    def __init__(
        self,
        *,
        status: str = "DELIVERED",
        code: str = "",
        fallback_url: str | None = None,
        result: dict[str, Any] | None = None,
        timeout: bool = False,
        error: Exception | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.fallback_url = fallback_url
        self.result = result
        self.timeout = timeout
        self.error = error
        self.commands: list[Any] = []

    async def enqueue(self, command: Any) -> str:
        if self.error is not None:
            raise self.error
        self.commands.append(command)
        return "0-1"

    async def await_result(self, command_id: Any, *, timeout_sec: float) -> dict[str, Any] | None:
        if self.timeout:
            return None
        if self.result is not None:
            return self.result
        return {
            "command_id": str(command_id),
            "status": self.status,
            "code": self.code,
            "fallback_url": self.fallback_url,
            "route_key": "bot:ext",
        }

    async def aclose(self) -> None:
        return None


class _FailingDedupeStore:
    async def reserve(self, key: str, ttl_sec: int) -> str | None:
        raise DedupeStoreError("redis down")

    async def exists(self, key: str) -> bool:
        raise DedupeStoreError("redis down")

    async def mark(self, key: str, owner: str, value: str, ttl_sec: int) -> bool:
        raise DedupeStoreError("redis down")

    async def get_value(self, key: str) -> str | None:
        raise DedupeStoreError("redis down")

    async def release(self, key: str, owner: str) -> bool:
        raise DedupeStoreError("redis down")

    async def renew(self, key: str, owner: str, ttl_sec: int) -> bool:
        raise DedupeStoreError("redis down")

    async def aclose(self) -> None:
        return None


def delivery_body(
    delivery_key: str | None = None, task_id: uuid.UUID | None = None
) -> dict[str, Any]:
    """构造投递请求体；task_id 与 delivery_key 必须指向同一 Task（契约要求）。"""
    resolved_task_id = task_id or uuid.uuid4()
    return {
        "tenant_id": "tenant-1",
        "task_id": str(resolved_task_id),
        "delivery_key": delivery_key or f"execution:{resolved_task_id}:final",
        "route": {
            "channel": "WECOM",
            "bot_id": "bot-1",
            "external_user_id": "ext-1",
            "external_conversation_id": "conv-1",
        },
        "message": {"type": "text", "text": "任务已完成：成功 18，失败 2。"},
        "artifact_ids": [],
    }


@asynccontextmanager
async def api_client(
    registry: ChannelRegistry,
    dedupe: DedupeStore,
    resolver: _FakeResolver | None = None,
    tenant: str = GATEWAY_TENANT,
    headers: dict[str, str] | None = None,
    streams: FakeDeliveryStreams | None = None,
    resolve_response: ChannelResolveResponse | None = None,
) -> AsyncIterator[AsyncClient]:
    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[get_dedupe_store] = lambda: dedupe
    console = FakeConsoleClient()
    console.resolve_response = resolve_response or _authorized_resolve()
    app.dependency_overrides[get_console_client] = lambda: console
    app.dependency_overrides[get_gateway_tenant] = lambda: tenant
    app.dependency_overrides[get_artifact_resolver] = lambda: resolver or _FakeResolver()
    app.dependency_overrides[get_delivery_streams] = lambda: streams or FakeDeliveryStreams()
    app.dependency_overrides[get_delivery_stream_wait_sec] = lambda: 0.1
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(
            transport=transport,
            base_url="http://test",
            headers=SERVICE_HEADERS if headers is None else headers,
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _registry_with(adapter: FakeChannelAdapter) -> ChannelRegistry:
    registry = ChannelRegistry()
    registry.register(adapter)
    return registry


async def test_delivery_without_service_identity_is_forbidden() -> None:
    """**没有服务身份就进不来**（2026-10-06 加固）。

    此前这个端点没有鉴权：任何能连上内网、知道产物键与一个有效 bot 的人，声明任意 `tenant_id`
    就能让网关把共享存储里的任意文件发给用户（实测：不带任何认证头、声明 `attacker-tenant`
    + 受害租户的存储键，HTTP 200，44 字节受害产物被真的发出去）。
    """
    adapter = FakeChannelAdapter()
    async with api_client(_registry_with(adapter), InMemoryDedupeStore(), headers={}) as client:
        response = await client.post("/internal/deliveries", json=delivery_body())

    assert response.status_code == 403, response.text
    assert not adapter.sent, "被拒的请求不得产生任何发送"

    # 错令牌同样拒（只有"配了且对得上"才放行）
    async with api_client(
        _registry_with(adapter), InMemoryDedupeStore(), headers={"X-Internal-Service": "wrong"}
    ) as client:
        wrong = await client.post("/internal/deliveries", json=delivery_body())
    assert wrong.status_code == 403


async def test_delivery_declaring_another_tenant_is_forbidden() -> None:
    """网关按**单租户**部署：投递声明的租户必须是它自己那个（否则就是在借它够别人的数据）。"""
    adapter = FakeChannelAdapter()
    body = delivery_body() | {"tenant_id": "attacker-tenant"}
    async with api_client(_registry_with(adapter), InMemoryDedupeStore()) as client:
        response = await client.post("/internal/deliveries", json=body)

    assert response.status_code == 403, response.text
    assert not adapter.sent


async def test_a_re_rendered_body_is_still_the_same_delivery() -> None:
    """同 key **换文案**仍算同一次交付（重新渲染不该变成不可重试的 409）。

    Worker 每次投递尝试都按**当下的**平台设置默认语言重新渲染正文
    （`build_delivery_message(task, locale)`）：语言一变，同一个 task/delivery_key 就会渲染出
    不同文案。指纹取的是**交付身份**（租户 / 路由 / 交付键 / 产物），不是正文 —— 否则一次无害的
    重试会被判成"另一个请求"，而 `409` 是不可重试的，投递就此永久失败。
    """
    adapter = FakeChannelAdapter()
    store = InMemoryDedupeStore()
    body = delivery_body()
    rerendered = {
        **body,
        "message": {**body["message"], "text": "Task finished: 18 succeeded, 2 failed."},
    }
    async with api_client(_registry_with(adapter), store) as client:
        first = await client.post("/internal/deliveries", json=body)
        second = await client.post("/internal/deliveries", json=rerendered)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json()["data"]["deduplicated"] is True
    assert len(adapter.sent) == 1, "重放不得再发一次"


async def test_service_identity_header_is_the_only_gate_before_the_tenant_check() -> None:
    """顺序：身份 → 租户。带对令牌 + 对租户才真正投出去（正控制，防上面两条恒真）。"""
    adapter = FakeChannelAdapter()
    async with api_client(_registry_with(adapter), InMemoryDedupeStore()) as client:
        response = await client.post("/internal/deliveries", json=delivery_body())

    assert response.status_code == 200, response.text
    assert len(adapter.sent) == 1


async def test_delivery_rechecks_receiver_permission_before_sending() -> None:
    """真实发送前按原入口复核：授权被撤销 ⇒ 403，绝不发出去。"""
    adapter = FakeChannelAdapter()
    denied = FakeConsoleClient()
    denied.resolve_response = _authorized_resolve().model_copy(update={"authorized": False})
    async with api_client(_registry_with(adapter), InMemoryDedupeStore()) as client:
        app.dependency_overrides[get_console_client] = lambda: denied
        response = await client.post("/internal/deliveries", json=delivery_body())

    assert response.status_code == 403, response.text
    assert not adapter.sent


async def test_first_delivery_is_accepted_and_sent() -> None:
    adapter = FakeChannelAdapter()
    async with api_client(_registry_with(adapter), InMemoryDedupeStore()) as client:
        response = await client.post("/internal/deliveries", json=delivery_body())

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == "0"
    assert body["data"] == {
        "accepted": True,
        "duplicate": False,
        "delivered": True,
        "deduplicated": False,
    }
    route, message = adapter.sent[0]
    assert route.bot_id == "bot-1"
    assert message.text == "任务已完成：成功 18，失败 2。"


async def test_duplicate_delivery_is_acknowledged_without_resending() -> None:
    adapter = FakeChannelAdapter()
    body = delivery_body()
    async with api_client(_registry_with(adapter), InMemoryDedupeStore()) as client:
        first = await client.post("/internal/deliveries", json=body)
        second = await client.post("/internal/deliveries", json=body)

    assert first.status_code == 200
    assert first.json()["data"] == {
        "accepted": True,
        "duplicate": False,
        "delivered": True,
        "deduplicated": False,
    }
    assert second.status_code == 200
    assert second.json()["data"] == {
        "accepted": True,
        "duplicate": True,
        "delivered": True,
        "deduplicated": True,
    }
    assert len(adapter.sent) == 1


async def test_null_dedupe_store_sends_every_delivery() -> None:
    adapter = FakeChannelAdapter()
    body = delivery_body()
    async with api_client(_registry_with(adapter), NullDedupeStore()) as client:
        first = await client.post("/internal/deliveries", json=body)
        second = await client.post("/internal/deliveries", json=body)

    assert first.json()["data"] == {
        "accepted": True,
        "duplicate": False,
        "delivered": True,
        "deduplicated": False,
    }
    assert second.json()["data"] == {
        "accepted": True,
        "duplicate": False,
        "delivered": True,
        "deduplicated": False,
    }
    assert len(adapter.sent) == 2


async def test_adapter_failure_returns_internal_error_and_keeps_retry_available() -> None:
    failing = _FailingAdapter()
    store = InMemoryDedupeStore()
    body = delivery_body()
    async with api_client(_registry_with(failing), store) as client:
        response = await client.post("/internal/deliveries", json=body)

    assert response.status_code == 500
    assert response.json()["code"] == "COMMON_INTERNAL_ERROR"
    assert await store.exists("muad:delivery:dedupe:" + body["delivery_key"]) is False

    working = FakeChannelAdapter()
    async with api_client(_registry_with(working), store) as client:
        retry = await client.post("/internal/deliveries", json=body)

    assert retry.status_code == 200
    assert retry.json()["data"] == {
        "accepted": True,
        "duplicate": False,
        "delivered": True,
        "deduplicated": False,
    }
    assert len(working.sent) == 1


async def test_channel_without_local_adapter_is_delegated_to_connector_stream() -> None:
    """本进程没有该通道的适配器 = 由持有连接的角色消费：入队，不假装本地发过。"""
    streams = FakeDeliveryStreams()
    async with api_client(ChannelRegistry(), InMemoryDedupeStore(), streams=streams) as client:
        response = await client.post("/internal/deliveries", json=delivery_body())

    assert response.status_code == 200, response.text
    assert response.json()["data"]["delivered"] is True
    assert len(streams.commands) == 1


async def test_dedupe_failure_returns_recoverable_not_sent_without_sending() -> None:
    """去重存储不可用时没有派发证据：返回可恢复未发，不绕过去重直接发。"""
    adapter = FakeChannelAdapter()
    async with api_client(_registry_with(adapter), _FailingDedupeStore()) as client:
        response = await client.post("/internal/deliveries", json=delivery_body())

    assert response.status_code == 200
    assert response.json()["data"] == {
        "accepted": False,
        "duplicate": False,
        "delivered": False,
        "deduplicated": False,
        "outcome": "NOT_SENT",
        "error_code": "DELIVERY_DEDUPE_UNAVAILABLE",
    }
    assert not adapter.sent


async def test_dedupe_failure_with_failing_adapter_still_does_not_send() -> None:
    adapter = _FailingAdapter()
    async with api_client(_registry_with(adapter), _FailingDedupeStore()) as client:
        response = await client.post("/internal/deliveries", json=delivery_body())

    assert response.status_code == 200
    assert response.json()["data"]["outcome"] == "NOT_SENT"
    assert response.json()["data"]["accepted"] is False


async def test_invalid_delivery_key_is_rejected() -> None:
    adapter = FakeChannelAdapter()
    async with api_client(_registry_with(adapter), InMemoryDedupeStore()) as client:
        response = await client.post("/internal/deliveries", json=delivery_body("not-a-key"))

    assert response.status_code == 422
    assert response.json()["code"] == "COMMON_VALIDATION_ERROR"


class _HttpProbe:
    """本地真实 HTTP 探针（真实 socket），记录渠道侧收到的投递。"""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._server: Any = None
        self._thread: Any = None
        self.url = ""

    def start(self) -> None:
        import http.server
        import threading

        probe = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length", "0"))
                payload = json.loads(self.rfile.read(length) or b"{}")
                probe.requests.append(payload)
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"accepted": true}')

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return None

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._server.server_port}/probe"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join(timeout=5)


class _ProbeAdapter(FakeChannelAdapter):
    def __init__(self, url: str, *, fail: bool = False, gate: asyncio.Event | None = None) -> None:
        super().__init__()
        self._url = url
        self._fail = fail
        self._gate = gate

    async def send(self, route, message) -> None:  # type: ignore[no-untyped-def]
        if self._fail:
            raise ChannelAdapterUnavailable("probe rejected")
        if self._gate is not None:
            await self._gate.wait()
        async with httpx.AsyncClient() as client:
            response = await client.post(
                self._url,
                json={"text": message.text, "bot_id": route.bot_id},
            )
            response.raise_for_status()


async def _redis_store() -> Any:
    import redis.asyncio
    from muad_common import SharedSettings
    from muad_im_gateway.infrastructure.dedupe import RedisDedupeStore

    url = SharedSettings().redis_url
    if not url:
        pytest.skip("REDIS_URL not configured")
    client = redis.asyncio.Redis.from_url(url)
    try:
        await client.ping()
    except Exception as exc:  # pragma: no cover - 环境缺失时跳过
        await client.aclose()
        pytest.skip(f"redis unavailable: {exc}")
    return client, RedisDedupeStore(client)


async def test_b121_atomic_dedupe_sends_once_under_concurrency() -> None:
    """并发同 delivery_key：SET NX 原子占位，渠道只被真实调用一次。"""
    probe = _HttpProbe()
    probe.start()
    client, store = await _redis_store()
    body = delivery_body()
    key = "muad:delivery:dedupe:" + body["delivery_key"]
    gate = asyncio.Event()
    adapter = _ProbeAdapter(probe.url, gate=gate)
    try:
        async with api_client(_registry_with(adapter), store) as api:
            first = asyncio.create_task(api.post("/internal/deliveries", json=body))
            await asyncio.sleep(0.1)
            try:
                second = await asyncio.wait_for(
                    api.post("/internal/deliveries", json=body), timeout=3
                )
            except TimeoutError as exc:
                gate.set()
                await first
                raise AssertionError("并发第二个请求被发送阻塞：缺少原子占位") from exc
            gate.set()
            first_response = await first
        assert first_response.status_code == 200
        assert first_response.json()["data"] == {
            "accepted": True,
            "duplicate": False,
            "delivered": True,
            "deduplicated": False,
        }
        # 占位中的重复：有界等待成功键后回可重试错误，绝不把占位当成功
        assert second.status_code >= 400
        assert second.json()["code"] == "COMMON_INTERNAL_ERROR"
        assert len(probe.requests) == 1
        ttl = await client.ttl(key)
        assert ttl > 6 * 24 * 3600, f"送达标记必须保留 7d，实际 {ttl}s"
    finally:
        await client.delete(key)
        await client.aclose()
        probe.stop()


async def test_b121_duplicate_after_delivery_is_acknowledged_as_delivered() -> None:
    probe = _HttpProbe()
    probe.start()
    client, store = await _redis_store()
    body = delivery_body()
    key = "muad:delivery:dedupe:" + body["delivery_key"]
    adapter = _ProbeAdapter(probe.url)
    try:
        async with api_client(_registry_with(adapter), store) as api:
            first = await api.post("/internal/deliveries", json=body)
            second = await api.post("/internal/deliveries", json=body)
        assert first.json()["data"] == {
            "accepted": True,
            "duplicate": False,
            "delivered": True,
            "deduplicated": False,
        }
        assert second.json()["data"] == {
            "accepted": True,
            "duplicate": True,
            "delivered": True,
            "deduplicated": True,
        }
        assert len(probe.requests) == 1
    finally:
        await client.delete(key)
        await client.aclose()
        probe.stop()


async def test_b121_failed_send_releases_placeholder_for_retry() -> None:
    probe = _HttpProbe()
    probe.start()
    client, store = await _redis_store()
    body = delivery_body()
    key = "muad:delivery:dedupe:" + body["delivery_key"]
    try:
        async with api_client(_registry_with(_ProbeAdapter(probe.url, fail=True)), store) as api:
            failed = await api.post("/internal/deliveries", json=body)
        assert failed.status_code == 500
        assert await client.exists(key) == 0, "发送失败必须释放占位，允许重试"

        async with api_client(_registry_with(_ProbeAdapter(probe.url)), store) as api:
            retried = await api.post("/internal/deliveries", json=body)
        assert retried.status_code == 200
        assert retried.json()["data"] == {
        "accepted": True,
        "duplicate": False,
        "delivered": True,
        "deduplicated": False,
    }
        assert len(probe.requests) == 1
    finally:
        await client.delete(key)
        await client.aclose()
        probe.stop()


async def test_b121_crash_window_releases_placeholder_without_faking_delivery() -> None:
    """占位后崩溃：占位带短 TTL，重试不会把未送达当成已送达，过期后真实补发。"""
    probe = _HttpProbe()
    probe.start()
    client, store = await _redis_store()
    body = delivery_body()
    key = "muad:delivery:dedupe:" + body["delivery_key"]
    await client.set(key, "in-flight", ex=1)
    adapter = _ProbeAdapter(probe.url)
    try:
        async with api_client(_registry_with(adapter), store) as api:
            during = await api.post("/internal/deliveries", json=body)
            # 只有占位、无成功键：有界等待后回可重试错误，不冒充已送达
            assert during.status_code >= 400
            assert during.json()["code"] == "COMMON_INTERNAL_ERROR"
            assert len(probe.requests) == 0
            await asyncio.sleep(1.2)
            after = await api.post("/internal/deliveries", json=body)
        assert after.json()["data"] == {
            "accepted": True,
            "duplicate": False,
            "delivered": True,
            "deduplicated": False,
        }
        assert len(probe.requests) == 1
    finally:
        await client.delete(key)
        await client.aclose()
        probe.stop()


async def test_expired_placeholder_cannot_delete_a_newer_delivered_marker() -> None:
    """**过期的旧主人不能动新主人的键**（2026-10-06；真实 Redis，不缩短 TTL、真等占位过期）。

    原实现里 `release` 是无条件 `DEL`、`mark` 是无条件 `SET`：A 占位后挂起、占位过期、B 完成
    真实发送并写下送达标记，A 随后失败释放 —— B 的标记被删掉，C 于是又真发一次（实测：三次
    调用发出两条真消息）。现在释放/升级都带所有者条件。
    """
    redis_client, store = await _redis_store()
    key = f"muad:delivery:dedupe:{uuid.uuid4()}"
    try:
        stale = await store.reserve(key, 1)
        assert stale is not None
        await asyncio.sleep(1.1)  # 占位过期（真实 TTL，不 mock 时钟）
        fresh = await store.reserve(key, 60)
        assert fresh is not None and fresh != stale
        assert await store.mark(key, fresh, delivered_value({"outcome": "DELIVERED"}), 3600) is True

        assert await store.release(key, stale) is False, "旧主人不得删掉新主人的标记"
        assert parse_delivered(await store.get_value(key)) is not None, "成功标记必须还在"
        assert await store.mark(key, stale, delivered_value({}), 3600) is False

        # 正控制：自己的占位仍然归自己管（否则上面那些 False 可能只是"什么都没生效"）
        own_key = f"muad:delivery:dedupe:{uuid.uuid4()}"
        owner = await store.reserve(own_key, 60)
        assert owner is not None
        assert await store.release(own_key, owner) is True
        assert await store.get_value(own_key) is None
    finally:
        await redis_client.delete(key)
        await redis_client.aclose()


async def test_b121_redis_unavailable_degrades_to_at_least_once() -> None:
    """Redis 不可用：不宣称 exactly-once，可能重复但每次都是真实发送。"""
    probe = _HttpProbe()
    probe.start()
    body = delivery_body()
    adapter = _ProbeAdapter(probe.url)
    async with api_client(_registry_with(adapter), NullDedupeStore()) as api:
        first = await api.post("/internal/deliveries", json=body)
        second = await api.post("/internal/deliveries", json=body)
    assert first.json()["data"] == {
        "accepted": True,
        "duplicate": False,
        "delivered": True,
        "deduplicated": False,
    }
    assert second.json()["data"] == {
        "accepted": True,
        "duplicate": False,
        "delivered": True,
        "deduplicated": False,
    }
    assert len(probe.requests) == 2
    probe.stop()


async def test_e05_runtime_pump_http_to_gateway_redis_probe_end_to_end() -> None:
    """E-05：Runtime 泵 → 真实 Gateway（ASGI）→ 真实 Redis → 本地渠道探针。"""
    from muad_agent_runtime.application.delivery_lease import delivery_policy_from_settings
    from muad_agent_runtime.application.message_delivery import (
        MessageDeliveryPayload,
        MessageDeliveryService,
    )
    from muad_agent_runtime.application.message_delivery_pump import (
        DeliveryPumpPolicy,
        GatewayMessageDeliverySender,
        MessageDeliveryPump,
    )
    from muad_agent_runtime.infrastructure.db import get_session_factory
    from muad_agent_runtime.infrastructure.models.runtime import MessageDelivery
    from muad_agent_worker.application.delivery_routes import upsert_delivery_route
    from muad_agent_worker.infrastructure.models.task import TaskExecution
    from muad_common import SharedSettings
    from muad_contracts import DeliveryRouteInput
    from sqlalchemy import text

    settings = SharedSettings()
    if not settings.database_url:
        pytest.skip("DATABASE_URL not configured")
    probe = _HttpProbe()
    probe.start()
    client, store = await _redis_store()
    adapter = _ProbeAdapter(probe.url)
    session_factory = get_session_factory()
    tenant_id = f"test-{uuid.uuid4()}"
    task_id = uuid.uuid4()
    now = datetime.now(UTC)
    try:
        async with session_factory() as session, session.begin():
            # 交付前的接收者复核要求"原入口同一个人"：路由、执行、Console 复核三处一致。
            route = DeliveryRouteInput(
                channel="WECOM", bot_id="bot-e05", external_user_id="ext-e05"
            )
            await upsert_delivery_route(
                session,
                tenant_id=tenant_id,
                platform_user_id=E05_PLATFORM_USER,
                route=route,
            )
            session.add(
                TaskExecution(
                    id=task_id,
                    tenant_id=tenant_id,
                    agent_id=E05_AGENT,
                    actor_user_id=uuid.uuid4(),
                    skill_id=uuid.uuid4(),
                    skill_artifact_id=uuid.uuid4(),
                    trigger_type="IMMEDIATE",
                    skill_execution_mode="ASYNC",
                    task_type="SKILL",
                    status="COMPLETED",
                    input_json={},
                    execution_snapshot_schema_version=1,
                    execution_snapshot_json={"schema_version": 1},
                    snapshot_hash="sha256:" + "a" * 64,
                    idempotency_key=f"e05-{task_id}",
                    priority=100,
                    attempt=0,
                    max_attempts=3,
                    not_before=now,
                    deadline_at=now + timedelta(hours=1),
                    finished_at=now,
                )
            )
            await session.flush()
            from muad_agent_runtime.application.message_delivery import (
                enqueue_message_delivery,
            )

            await enqueue_message_delivery(
                session,
                tenant_id=tenant_id,
                owner_type="TASK",
                owner_id=task_id,
                message_key=f"execution:{task_id}:final",
                kind="TASK_RESULT",
                route=route,
                payload=MessageDeliveryPayload(text="结果"),
                agent_id=E05_AGENT,
                platform_user_id=E05_PLATFORM_USER,
            )
        # 网关按**单租户**部署：投递声明的租户必须等于它配置的租户（这条链路里就是任务租户）
        async with api_client(
            _registry_with(adapter),
            store,
            tenant=tenant_id,
            resolve_response=ChannelResolveResponse(
                bound=True,
                entry_id=uuid.uuid4(),
                agent_id=E05_AGENT,
                platform_user_id=E05_PLATFORM_USER,
                authorized=True,
            ),
        ) as gateway_http:
            # 重放要**逐字节用真实发过的那份请求体**：投递端点按请求指纹判
            # "同 key 是不是同一次请求"，自己另拼一份等于换了个请求。
            worker_client = _RecordingDeliveryClient(
                "http://gateway", client=gateway_http, service_token=INTERNAL_TOKEN
            )
            provider = lambda: session_factory  # noqa: E731 - typed provider
            pump = MessageDeliveryPump(
                provider,
                MessageDeliveryService(provider, delivery_policy_from_settings(None)),
                GatewayMessageDeliverySender(worker_client),
                DeliveryPumpPolicy.from_settings(settings),
            )
            try:
                await pump.run_once()
                await pump.drain()
            finally:
                await pump.close()
                await worker_client.aclose()
            assert len(probe.requests) == 1

            assert worker_client.last_body is not None
            replay = await gateway_http.post("/internal/deliveries", json=worker_client.last_body)
            assert replay.status_code == 200
            assert replay.json()["data"] == {
                "accepted": True,
                "duplicate": True,
                "delivered": True,
                "deduplicated": True,
            }
            assert len(probe.requests) == 1, "Redis 正常时重放不得重复发送"

        async with session_factory() as session:
            state = await session.scalar(
                select(MessageDelivery.status).where(
                    MessageDelivery.tenant_id == tenant_id,
                    MessageDelivery.owner_id == task_id,
                )
            )
            assert state == "DELIVERED"
    finally:
        await client.aclose()
        async with session_factory() as session:
            await session.execute(
                text("DELETE FROM runtime.message_delivery_attempt WHERE tenant_id = :t"),
                {"t": tenant_id},
            )
            await session.execute(
                text("DELETE FROM runtime.message_delivery WHERE tenant_id = :t"), {"t": tenant_id}
            )
            await session.execute(
                text("DELETE FROM task.task_event WHERE tenant_id = :t"), {"t": tenant_id}
            )
            await session.execute(
                text("DELETE FROM task.task_delivery_attempt WHERE tenant_id = :t"), {"t": tenant_id}
            )
            await session.execute(
                text("DELETE FROM task.task_delivery WHERE tenant_id = :t"), {"t": tenant_id}
            )
            await session.execute(
                text("DELETE FROM task.task_execution WHERE tenant_id = :t"), {"t": tenant_id}
            )
            await session.execute(
                text("DELETE FROM task.delivery_route WHERE tenant_id = :t"), {"t": tenant_id}
            )
            await session.commit()
        probe.stop()

# ---------------------------------------------------------------------------
# B-117: 主动投递响应与渠道错误（真实 Gateway HTTP→生产 WeComAdapter→真实 Redis/本地 WS）
# ---------------------------------------------------------------------------

B117_BOT_A = "bot-b117-a"
B117_BOT_B = "bot-b117-b"
B117_SECRET = "b117-secret"
B117_EXTERNAL_USER = "ext-b117"
B117_CHAT = "chat-b117"
DELIVERY_TTL_SEC = 604800
DELIVERY_IN_FLIGHT_WAIT_SEC = 2.0  # 与生产常量一致（有界等待成功键）


def _b117_bot(bot_id: str) -> BotSnapshotItem:
    return BotSnapshotItem(
        bot_account_id=uuid.uuid4(), bot_id=bot_id, secret=B117_SECRET, agent_id=uuid.uuid4()
    )


def _b117_body(*, bot_id: str = B117_BOT_A, delivery_key: str | None = None) -> dict[str, Any]:
    key = delivery_key or f"execution:{uuid.uuid4()}:final"
    return {
        "tenant_id": "tenant-1",
        "task_id": key.split(":")[1],
        "delivery_key": key,
        "route": {
            "channel": "WECOM",
            "bot_id": bot_id,
            "external_user_id": B117_EXTERNAL_USER,
            "external_conversation_id": B117_CHAT,
        },
        "message": {"type": "text", "text": "任务已完成：成功 18，失败 2。"},
        "artifact_ids": [str(uuid.uuid4())],  # 大结果引用：不得转成 IM 下载入口
    }


class _StubStreams:
    """本地适配器路径的占位：本文件不测 Stream 分支（见 test_delivery_stream.py）。"""

    async def enqueue(self, command):  # type: ignore[no-untyped-def]
        raise AssertionError("local adapter path must not enqueue")

    async def await_result(self, command_id, *, timeout_sec):  # type: ignore[no-untyped-def]
        raise AssertionError("local adapter path must not await results")

    async def aclose(self) -> None:
        return None


@asynccontextmanager
async def _b117_gateway_http(registry: ChannelRegistry, dedupe: Any) -> AsyncIterator[AsyncClient]:
    """真实 Gateway HTTP（uvicorn + 真实 socket；lifespan 关闭只保留依赖注入）。"""
    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[get_dedupe_store] = lambda: dedupe
    console = FakeConsoleClient()
    console.resolve_response = _authorized_resolve()
    app.dependency_overrides[get_console_client] = lambda: console
    app.dependency_overrides[get_gateway_tenant] = lambda: GATEWAY_TENANT
    app.dependency_overrides[get_artifact_resolver] = lambda: _FakeResolver()
    app.dependency_overrides[get_delivery_streams] = lambda: _StubStreams()
    app.dependency_overrides[get_delivery_stream_wait_sec] = lambda: 0.05
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    try:
        deadline = time.monotonic() + 15.0
        while not server.started and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert server.started, "gateway 未在超时内监听"
        async with AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=30.0, headers=SERVICE_HEADERS
        ) as client:
            yield client
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=15.0)
        app.dependency_overrides.clear()


@asynccontextmanager
async def _b117_wecom_stack(
    bots: list[str], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[ChannelRegistry, WeComAdapter, Any]]:
    """生产 WeComAdapter → 官方 SDK → 真实本地 WS 探针（真实 TLS socket）。"""
    probe = WeComProbe(expected_bots={bot_id: B117_SECRET for bot_id in bots})
    await probe.start()
    monkeypatch.setenv("WECOM_WS_URL", probe.ws_url)
    monkeypatch.setenv("WECOM_WS_CA_FILE", str(probe.cert_path))
    adapter = WeComAdapter(
        bots=[_b117_bot(bot_id) for bot_id in bots],
        backoff_base_sec=0.2,
        backoff_max_sec=0.5,
        liveness_interval_sec=0.2,
    )
    registry = ChannelRegistry()
    registry.register(adapter)
    await registry.start_all()
    try:
        yield registry, adapter, probe
    finally:
        await registry.stop_all()
        await probe.stop()


async def _b117_wait_connected(adapter: WeComAdapter, bot_id: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if adapter.connection_states.get(bot_id) is ConnectionState.CONNECTED:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{bot_id} 未在真实 WS 上完成认证")


def _b117_sent_frames(probe: Any) -> dict[str, str]:
    """探针回读：bot_id（按连接归属）→ 出站文本。"""
    return {
        probe.connection_bots[item.connection]: frame_text(item.frame)
        for item in probe.received
        if item.frame.get("cmd") == "aibot_send_msg"
    }


async def test_b117_replay_is_deduplicated_with_7d_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    redis_client, store = await _redis_store()
    body = _b117_body()
    key = "muad:delivery:dedupe:" + body["delivery_key"]
    try:
        async with _b117_wecom_stack([B117_BOT_A], monkeypatch) as (registry, adapter, probe):
            await _b117_wait_connected(adapter, B117_BOT_A)
            async with _b117_gateway_http(registry, store) as http:
                first = await http.post("/internal/deliveries", json=body)
                assert first.status_code == 200, first.text
                assert first.json()["data"] == {
                    "accepted": True,
                    "duplicate": False,
                    "delivered": True,
                    "deduplicated": False,
                }
                frames = await probe.wait_for_replies(1)
                sent_text = frame_text(frames[-1])
                assert sent_text == body["message"]["text"]  # 不追加下载入口/链接
                assert body["artifact_ids"][0] not in sent_text

                replay = await http.post("/internal/deliveries", json=body)
                assert replay.status_code == 200, replay.text
                assert replay.json()["data"] == {
                    "accepted": True,
                    "duplicate": True,
                    "delivered": True,
                    "deduplicated": True,
                }
                await asyncio.sleep(0.3)
                assert len(probe.replies) == 1, "重放不得再次发送"

                ttl = await redis_client.ttl(key)
                assert DELIVERY_TTL_SEC - 60 < ttl <= DELIVERY_TTL_SEC
    finally:
        await redis_client.delete(key)
        await redis_client.aclose()


async def test_b117_delivery_uses_bot_from_route(monkeypatch: pytest.MonkeyPatch) -> None:
    redis_client, store = await _redis_store()
    body_a = _b117_body(bot_id=B117_BOT_A)
    body_b = _b117_body(bot_id=B117_BOT_B)
    keys = [
        "muad:delivery:dedupe:" + body_a["delivery_key"],
        "muad:delivery:dedupe:" + body_b["delivery_key"],
    ]
    try:
        async with _b117_wecom_stack([B117_BOT_A, B117_BOT_B], monkeypatch) as (
            registry,
            adapter,
            probe,
        ):
            await _b117_wait_connected(adapter, B117_BOT_A)
            await _b117_wait_connected(adapter, B117_BOT_B)
            async with _b117_gateway_http(registry, store) as http:
                for body in (body_a, body_b):
                    response = await http.post("/internal/deliveries", json=body)
                    assert response.status_code == 200, response.text
                await probe.wait_for_replies(2)
                sent = _b117_sent_frames(probe)
                assert sent == {
                    B117_BOT_A: body_a["message"]["text"],
                    B117_BOT_B: body_b["message"]["text"],
                }
    finally:
        for key in keys:
            await redis_client.delete(key)
        await redis_client.aclose()


async def test_b117_unknown_bot_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    redis_client, store = await _redis_store()
    body = _b117_body(bot_id="bot-b117-missing")
    try:
        async with _b117_wecom_stack([B117_BOT_A], monkeypatch) as (registry, _adapter, probe):
            async with _b117_gateway_http(registry, store) as http:
                response = await http.post("/internal/deliveries", json=body)
            assert response.status_code == 404, response.text
            assert response.json()["code"] == "BOT_NOT_FOUND"
            assert probe.replies == []
    finally:
        await redis_client.delete("muad:delivery:dedupe:" + body["delivery_key"])
        await redis_client.aclose()


async def test_b117_send_failure_is_not_accepted_and_allows_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis_client, store = await _redis_store()
    body = _b117_body()
    key = "muad:delivery:dedupe:" + body["delivery_key"]
    try:
        async with _b117_wecom_stack([B117_BOT_A], monkeypatch) as (registry, adapter, probe):
            await _b117_wait_connected(adapter, B117_BOT_A)
            probe.fail_reply_bots.add(B117_BOT_A)  # 故障注入：SDK 发送失败
            async with _b117_gateway_http(registry, store) as http:
                failed = await http.post("/internal/deliveries", json=body)
                assert failed.status_code >= 400, failed.text
                assert failed.json()["code"] == "COMMON_INTERNAL_ERROR"
                assert (failed.json().get("data") or {}).get("accepted") is not True

                probe.clear_injections()
                retried = await http.post("/internal/deliveries", json=body)
                assert retried.status_code == 200, retried.text
                assert retried.json()["data"]["delivered"] is True
                assert retried.json()["data"]["deduplicated"] is False
    finally:
        await redis_client.delete(key)
        await redis_client.aclose()


async def test_b117_in_flight_duplicate_is_not_reported_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis_client, store = await _redis_store()
    body = _b117_body()
    key = "muad:delivery:dedupe:" + body["delivery_key"]
    try:
        async with _b117_wecom_stack([B117_BOT_A], monkeypatch) as (registry, adapter, probe):
            await _b117_wait_connected(adapter, B117_BOT_A)
            # 只占位、未送达（模拟另一实例正在发送或上一轮崩溃窗口）
            owner = await store.reserve(key, int(DELIVERY_IN_FLIGHT_WAIT_SEC * 5))
            assert owner is not None
            async with _b117_gateway_http(registry, store) as http:
                started = time.monotonic()
                pending = await http.post("/internal/deliveries", json=body)
                elapsed = time.monotonic() - started
                assert pending.status_code >= 400, pending.text
                assert pending.json()["code"] == "COMMON_INTERNAL_ERROR"
                assert elapsed >= DELIVERY_IN_FLIGHT_WAIT_SEC  # 有界等待后才报可重试错误
                assert probe.replies == [], "占位中的重复不得触发发送"

                # 成功键落库后，同一 key 的重放按去重成功返回
                assert await store.mark(key, owner, delivered_value({}), DELIVERY_TTL_SEC) is True
                replayed = await http.post("/internal/deliveries", json=body)
                assert replayed.status_code == 200, replayed.text
                assert replayed.json()["data"]["deduplicated"] is True
                assert probe.replies == []
    finally:
        await redis_client.delete(key)
        await redis_client.aclose()


async def test_delivery_response_parses_into_the_contract_model() -> None:
    """**网关发出的响应必须能被契约解析**（`DeliveryResponse` 是调用方手里的模型）。

    这条守卫是 2026-10-03 真机事故的直接产物：网关自始就发 `duplicate`，而 `DeliveryResponse`
    **没声明它**，`ContractModel` 又是 `extra="forbid"` ⇒ runtime 那条**严格解析**的调用方
    （TASK-006 的会话内交付）一 `model_validate` 就抛
    `ValidationError: duplicate — Extra inputs are not permitted`，**把一次已经成功的投递报成了失败**
    ——用户被告知"文件发不出去、可重试"，而文件其实已经到了。

    worker 那条路径读得松散（`response.json().get("data")`）所以一直没露；验收里也只断言了
    "用户收到帧"，没断言"工具结果说成功"。这条测试补的就是那个缺口：**两条路径（首投 + 重放）
    的响应都必须无条件过契约**。日后谁再往响应里加字段而忘了改契约，这里会先红。
    """
    adapter = FakeChannelAdapter()
    body = delivery_body()
    async with api_client(_registry_with(adapter), InMemoryDedupeStore()) as client:
        first = (await client.post("/internal/deliveries", json=body)).json()["data"]
        replay = (await client.post("/internal/deliveries", json=body)).json()["data"]

    for label, data in (("首投", first), ("重放", replay)):
        parsed = DeliveryResponse.model_validate(data)  # 抛 ValidationError 即失败
        assert parsed.accepted is True, label
        assert parsed.delivered is True, label
    assert DeliveryResponse.model_validate(first).deduplicated is False
    assert DeliveryResponse.model_validate(replay).deduplicated is True


def _terminal_body(*, status: str, error_code: str | None = None) -> dict[str, object]:
    run_id = uuid.uuid4()
    return {
        "tenant_id": GATEWAY_TENANT,
        "delivery_key": f"run:{run_id}:terminal",
        "route": {
            "channel": "WECOM",
            "bot_id": "bot-1",
            "external_user_id": "ext-1",
            "external_conversation_id": "conv-1",
        },
        "message": {
            "type": "terminal",
            "text": "",
            "status": status,
            "error_code": error_code,
        },
        "message_id": "msg-terminal-1",
    }


async def test_terminal_delivery_renders_cancelled_text() -> None:
    """终态空正文：取消由 Gateway 渲染“已停止”文案（消息目录不在 Runtime 复制）。"""
    adapter = FakeChannelAdapter()
    async with api_client(_registry_with(adapter), InMemoryDedupeStore()) as client:
        response = await client.post(
            "/internal/deliveries", json=_terminal_body(status="CANCELLED")
        )
    assert response.status_code == 200, response.text
    assert adapter.sent[0][1].text == "当前任务已停止"


async def test_terminal_delivery_renders_error_code_text() -> None:
    adapter = FakeChannelAdapter()
    async with api_client(_registry_with(adapter), InMemoryDedupeStore()) as client:
        response = await client.post(
            "/internal/deliveries",
            json=_terminal_body(status="FAILED", error_code="RUN_DEADLINE_EXCEEDED"),
        )
    assert response.status_code == 200, response.text
    assert "超时" in adapter.sent[0][1].text


async def test_terminal_delivery_renders_abandoned_as_broken_stream_text() -> None:
    adapter = FakeChannelAdapter()
    async with api_client(_registry_with(adapter), InMemoryDedupeStore()) as client:
        response = await client.post(
            "/internal/deliveries",
            json=_terminal_body(status="FAILED", error_code="RUN_ABANDONED"),
        )
    assert response.status_code == 200, response.text
    assert "中断" in adapter.sent[0][1].text


async def test_question_delivery_targets_the_original_reply_stream(catalog) -> None:
    body = DeliveryRequest.model_validate(
        delivery_body()
        | {
            "message": {"type": "question", "text": "请确认"},
            "message_id": "inbound-1",
        }
    )

    command = await _build_command(body, catalog, None)

    assert command.kind is DeliveryKind.TERMINAL
    assert command.message_id == "inbound-1"
    assert command.payload == {"question": True}


def test_dedupe_key_is_partitioned_by_target() -> None:
    body = DeliveryRequest.model_validate(delivery_body())
    other = body.model_copy(update={"target_key": "WECOM:other"})
    assert _dedupe_key(body) != _dedupe_key(other)
    assert _dedupe_key(body) == _dedupe_key(body)
