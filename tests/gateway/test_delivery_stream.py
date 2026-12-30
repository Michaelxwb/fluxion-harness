"""投递 facade 的 Stream 分支（API-04/05/06）：入队 + 有界等待，不把占位当成功。

本进程没有通道适配器（或适配器没有进程内直发能力）时，`/internal/deliveries` 必须
`校验 → XADD im.outbound → 有界等待结果`；只有明确未发才允许释放占位重试。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from typing import Any, Literal

import httpx
import pytest
import sqlalchemy as sa
from fakes import FakeConsoleClient
from fastapi import FastAPI, Request, Response
from httpx import ASGITransport, AsyncClient
from muad_agent_runtime.api.artifacts import router as artifacts_router
from muad_agent_runtime.application.delivery_lease import DeliveryPolicy
from muad_agent_runtime.application.message_delivery import (
    MessageDeliveryPayload,
    MessageDeliveryService,
    enqueue_message_delivery,
)
from muad_agent_runtime.application.message_delivery_pump import (
    DeliveryPumpPolicy,
    GatewayMessageDeliverySender,
    MessageDeliveryPump,
)
from muad_agent_runtime.infrastructure.db import SessionFactory, get_session
from muad_agent_runtime.infrastructure.gateway_delivery_client import GatewayDeliveryClient
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    MessageDelivery,
    MessageDeliveryAttempt,
)
from muad_api import install_api_foundation
from muad_console_platform.api import internal_channel
from muad_console_platform.infrastructure.models.control import ArtifactDeliveryAudit
from muad_contracts import (
    ArtifactDeliveryAuditRequest,
    AttachmentRef,
    ChannelResolveResponse,
    DeliveryRequest,
    DeliveryRouteInput,
)
from muad_contracts.delivery import delivery_target_key
from muad_contracts.im import DeliveryCommand, command_result_key, outbound_stream_key_for
from muad_im_connector.channels.outcomes import SendRejected
from muad_im_connector.lease import RedisLeaseManager
from muad_im_connector.outbound import CommandExecutor
from muad_im_connector.reply_store import ReplyStore
from muad_im_gateway.api.deps import (
    get_artifact_resolver,
    get_console_client,
    get_dedupe_store,
    get_delivery_stream_wait_sec,
    get_delivery_streams,
    get_gateway_tenant,
    get_registry,
)
from muad_im_gateway.application.console_client import ConsoleClient
from muad_im_gateway.channels.base import ChannelRegistry
from muad_im_gateway.channels.webchat import WebchatChannelAdapter
from muad_im_gateway.channels.webhook import WebhookChannelAdapter, WebhookChannelConfig
from muad_im_gateway.infrastructure.artifact_resolver import (
    ArtifactResolveError,
    ArtifactResolverPort,
    HttpArtifactResolver,
)
from muad_im_gateway.infrastructure.dedupe import (
    DedupeStore,
    DedupeStoreError,
    InMemoryDedupeStore,
    RedisDedupeStore,
)
from muad_im_gateway.infrastructure.streams import DeliveryStreams, DeliveryStreamsError
from muad_im_gateway.main import app
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.middleware.base import RequestResponseEndpoint

from tests.acceptance.im_gateway.test_connector_primitives import RecordingChannel
from tests.agent_runtime.memory_confirmation_resume_support import serve
from tests.internal_service import TOKEN as INTERNAL_TOKEN
from tests.internal_service import internal_service_token  # noqa: F401  (fixture 注册)

GATEWAY_TENANT = "tenant-1"
SERVICE_HEADERS = {"X-Internal-Service": INTERNAL_TOKEN}
DELIVERIES_URL = "/internal/deliveries"
RECEIPT_URL = f"{DELIVERIES_URL}/receipt"


class _Streams:
    def __init__(
        self,
        *,
        status: str = "DELIVERED",
        code: str = "",
        fallback_url: str | None = None,
        route_key: str = "bot-1:ext-1",
        parts: list[dict[str, Any]] | None = None,
        timeout: bool = False,
        error: Exception | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.fallback_url = fallback_url
        self.route_key = route_key
        self.parts = parts or []
        self.timeout = timeout
        self.error = error
        self.commands: list[Any] = []

    async def enqueue(self, command: Any) -> str:
        if self.error is not None:
            raise self.error
        self.commands.append(command)
        return "1-1"

    async def await_result(self, command_id: Any, *, timeout_sec: float) -> dict[str, Any] | None:
        if self.timeout:
            return None
        return {
            "status": self.status,
            "code": self.code,
            "fallback_url": self.fallback_url,
            "route_key": self.route_key,
            "parts": self.parts,
        }

    async def aclose(self) -> None:
        return None


class _Resolver:
    def __init__(self, ref: AttachmentRef | None = None) -> None:
        self.ref = ref

    async def resolve(self, artifact_id: uuid.UUID, *, tenant_id: str) -> AttachmentRef:
        assert self.ref is not None
        return self.ref

    async def aclose(self) -> None:
        return None


class _Sink:
    def __init__(self) -> None:
        self.delivered: list[Any] = []

    async def deliver(self, route: Any, message: Any) -> None:
        self.delivered.append((route, message))

    async def deliver_stream(self, route: Any, chunks: Any) -> None:
        self.delivered.append((route, "".join([chunk async for chunk in chunks])))


def _body(*, text: str = "任务已完成") -> dict[str, Any]:
    task_id = uuid.uuid4()
    return {
        "tenant_id": GATEWAY_TENANT,
        "task_id": str(task_id),
        "delivery_key": f"execution:{task_id}:final",
        "route": {
            "channel": "WECOM",
            "bot_id": "bot-1",
            "external_user_id": "ext-1",
            "external_conversation_id": "conv-1",
        },
        "message": {"type": "text", "text": text},
        "artifact_ids": [],
    }


def _artifact_body(ref: AttachmentRef) -> dict[str, Any]:
    return {
        "tenant_id": GATEWAY_TENANT,
        "delivery_key": f"run:{uuid.uuid4()}:{ref.artifact_id}",
        "route": {"channel": "WECOM", "bot_id": "bot-1", "external_user_id": "ext-1"},
        "message": {"type": "artifact", "text": "", "artifact": ref.model_dump(mode="json")},
        "artifact_ids": [str(ref.artifact_id)],
    }


def _artifact() -> AttachmentRef:
    return AttachmentRef(
        artifact_id=uuid.uuid4(),
        storage_key="artifacts/out.bin",
        kind="DOCUMENT",
        media_type="application/octet-stream",
        size=4,
        filename="out.bin",
        checksum="sha256:" + "b" * 64,
    )


@asynccontextmanager
async def _client(
    registry: ChannelRegistry,
    streams: _Streams | DeliveryStreams,
    *,
    dedupe: DedupeStore | None = None,
    resolver: ArtifactResolverPort | None = None,
    wait_sec: float = 0.05,
    console: FakeConsoleClient | None = None,
) -> AsyncIterator[AsyncClient]:
    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[get_dedupe_store] = lambda: dedupe or InMemoryDedupeStore()
    console = console or FakeConsoleClient()
    console.resolve_response = ChannelResolveResponse(
        bound=True,
        entry_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        platform_user_id=uuid.uuid4(),
        authorized=True,
    )
    app.dependency_overrides[get_console_client] = lambda: console
    app.dependency_overrides[get_gateway_tenant] = lambda: GATEWAY_TENANT
    app.dependency_overrides[get_artifact_resolver] = lambda: resolver or _Resolver()
    app.dependency_overrides[get_delivery_streams] = lambda: streams
    app.dependency_overrides[get_delivery_stream_wait_sec] = lambda: wait_sec
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(
            transport=transport, base_url="http://test", headers=SERVICE_HEADERS
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def test_channel_without_local_adapter_enqueues_one_command() -> None:
    streams = _Streams()
    async with _client(ChannelRegistry(), streams) as client:
        response = await client.post(DELIVERIES_URL, json=_body())

    assert response.status_code == 200, response.text
    assert response.json()["data"] == {
        "accepted": True,
        "duplicate": False,
        "delivered": True,
        "deduplicated": False,
    }
    assert len(streams.commands) == 1
    command = streams.commands[0]
    assert command.channel == "WECOM"
    assert command.tenant_id == GATEWAY_TENANT
    assert command.bot_id == "bot-1"
    assert command.kind.value == "TEXT"
    assert command.text == "任务已完成"
    assert command.created_at is not None


async def test_fanout_to_two_targets_enqueues_distinct_commands() -> None:
    """同一 delivery_key 扇出到两个目标：命令必须各带 target_key。

    Connector 的持久回执按 (tenant, delivery_key, target_key) 仲裁；Gateway 在命令上
    丢掉 target_key 会让第二个 bot 命中第一个目标的回执而不发送。
    """
    streams = _Streams()
    task_id = uuid.uuid4()
    bodies: list[dict[str, Any]] = []
    for bot_id, target_key in (("bot-1", "WECOM:first"), ("bot-2", "WECOM:second")):
        body = _body()
        body["task_id"] = str(task_id)
        body["delivery_key"] = f"execution:{task_id}:final"
        body["target_key"] = target_key
        body["route"]["bot_id"] = bot_id
        bodies.append(body)

    async with _client(ChannelRegistry(), streams) as client:
        for body in bodies:
            response = await client.post(DELIVERIES_URL, json=body)
            assert response.status_code == 200, response.text

    assert [command.bot_id for command in streams.commands] == ["bot-1", "bot-2"]
    assert [command.target_key for command in streams.commands] == [
        "WECOM:first",
        "WECOM:second",
    ]


async def test_non_local_adapter_uses_the_stream() -> None:
    """有适配器但不具备进程内直发能力（webhook）⇒ 同样交给 im.outbound。"""
    streams = _Streams()
    registry = ChannelRegistry()
    registry.register(WebhookChannelAdapter(WebhookChannelConfig(channel="WECOM", secret="s")))
    async with _client(registry, streams) as client:
        response = await client.post(DELIVERIES_URL, json=_body())

    assert response.status_code == 200, response.text
    assert len(streams.commands) == 1


async def test_stream_timeout_returns_unknown_outcome_and_keeps_evidence() -> None:
    dedupe = InMemoryDedupeStore()
    streams = _Streams(timeout=True)
    body = _body()
    async with _client(ChannelRegistry(), streams, dedupe=dedupe) as client:
        response = await client.post(DELIVERIES_URL, json=body)
        replay = (await client.post(DELIVERIES_URL, json=body)).json()["data"]

    assert replay["outcome"] == "UNKNOWN" and replay["deduplicated"]
    assert len(streams.commands) == 1

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["accepted"] is False and data["delivered"] is False
    assert data["outcome"] == "UNKNOWN"
    assert data["error_code"] == "DELIVERY_OUTCOME_UNKNOWN"
    assert await dedupe.exists(f"muad:delivery:dedupe:{body['delivery_key']}") is True


@pytest.mark.contract
async def test_receipt_lookup_requires_service_tenant_and_attempt() -> None:
    streams, body = _Streams(), _body()
    async with _client(ChannelRegistry(), streams) as client:
        denied = await client.post(RECEIPT_URL, json=body, headers={"X-Internal-Service": ""})
        assert denied.status_code == 403
        other = await client.post(RECEIPT_URL, json={**body, "tenant_id": "other"})
        assert other.status_code == 403
        assert (await client.post(RECEIPT_URL, json=body)).status_code == 422
    assert not streams.commands


async def test_stream_failed_result_is_not_reported_as_delivered() -> None:
    dedupe = InMemoryDedupeStore()
    streams = _Streams(status="FAILED", code="COMMAND_EXECUTION_FAILED")
    body = _body()
    async with _client(ChannelRegistry(), streams, dedupe=dedupe) as client:
        response = await client.post(DELIVERIES_URL, json=body)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["accepted"] is False and data["delivered"] is False
    assert data["outcome"] == "FAILED"
    assert data["error_code"] == "COMMAND_EXECUTION_FAILED"
    assert await dedupe.exists(f"muad:delivery:dedupe:{body['delivery_key']}") is True


async def test_stream_enqueue_failure_is_explicit() -> None:
    streams = _Streams(error=DeliveryStreamsError("redis down"))
    async with _client(ChannelRegistry(), streams) as client:
        response = await client.post(DELIVERIES_URL, json=_body())

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["accepted"] is False and data["delivered"] is False
    assert data["outcome"] == "NOT_SENT"
    assert data["error_code"] == "DELIVERY_STREAM_UNAVAILABLE"


async def test_stream_result_read_failure_after_enqueue_is_unknown() -> None:
    class _ReadFailureStreams(_Streams):
        async def await_result(self, command_id: Any, *, timeout_sec: float) -> Any:
            raise DeliveryStreamsError("redis read down after enqueue")

    dedupe = InMemoryDedupeStore()
    streams = _ReadFailureStreams()
    body = _body()
    async with _client(ChannelRegistry(), streams, dedupe=dedupe) as client:
        response = await client.post(DELIVERIES_URL, json=body)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["accepted"] is False and data["delivered"] is False
    assert data["outcome"] == "UNKNOWN"
    assert data["error_code"] == "DELIVERY_OUTCOME_UNKNOWN"
    assert await dedupe.exists(f"muad:delivery:dedupe:{body['delivery_key']}") is True


async def test_degraded_artifact_result_surfaces_outcome_and_adapter_route_key() -> None:
    ref = _artifact()
    streams = _Streams(
        status="DEGRADED",
        code="ARTIFACT_DEGRADED",
        fallback_url="https://example.invalid/fetch",
        route_key="bot-1:ext-1",
    )
    console = FakeConsoleClient()
    async with _client(
        ChannelRegistry(), streams, resolver=_Resolver(ref), console=console
    ) as client:
        response = await client.post(DELIVERIES_URL, json=_artifact_body(ref))

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["outcome"] == "DEGRADED"
    assert data["fallback_url"] == "https://example.invalid/fetch"
    assert len(streams.commands) == 1
    assert streams.commands[0].kind.value == "ARTIFACT"
    assert console.delivery_audit_calls, "产物交付必须写审计"
    audit, tenant_id = console.delivery_audit_calls[-1]
    assert tenant_id == GATEWAY_TENANT
    assert audit.outcome == "DEGRADED"
    assert audit.route_key == "bot-1:ext-1"


async def test_webchat_local_adapter_does_not_enter_the_stream() -> None:
    """WEBCHAT 的持久入箱/SSE 面是进程内能力：走既有路径，不进 Stream。"""
    sink = _Sink()
    registry = ChannelRegistry()
    registry.register(WebchatChannelAdapter(sink=sink))
    streams = _Streams()
    body = _body()
    body["route"]["channel"] = "WEBCHAT"
    async with _client(registry, streams) as client:
        await registry.get("WEBCHAT").start()
        response = await client.post(DELIVERIES_URL, json=body)

    assert response.status_code == 200, response.text
    assert streams.commands == []
    assert len(sink.delivered) == 1


@pytest.mark.parametrize("status", ["FAILED", "EXPIRED", "FENCED"])
async def test_non_success_connector_statuses_are_not_delivered(status: str) -> None:
    streams = _Streams(status=status, code="X")
    async with _client(ChannelRegistry(), streams) as client:
        response = await client.post(DELIVERIES_URL, json=_body())

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["accepted"] is False and data["delivered"] is False
    assert data["outcome"] == ("FAILED" if status == "FAILED" else "UNKNOWN")


class _Files(_Resolver):
    def __init__(self, refs: tuple[AttachmentRef, ...]) -> None:
        self.refs = {ref.artifact_id: ref for ref in refs}

    async def resolve(self, artifact_id: uuid.UUID, *, tenant_id: str) -> AttachmentRef:
        return self.refs[artifact_id]


def _files_body(refs: tuple[AttachmentRef, ...], text: str = "") -> dict[str, Any]:
    body = _body()
    body["message"] = {
        "type": "message", "text": text,
        "attachments": [ref.model_dump(mode="json") for ref in refs],
    }
    return body


async def test_gateway_failure_envelope_preserves_delivery_parts() -> None:
    streams = _Streams(
        status="FAILED",
        code="COMMAND_EXECUTION_FAILED",
        parts=[
            {"kind": "TEXT", "ordinal": 0, "status": "DELIVERED"},
            {"kind": "ATTACHMENT", "ordinal": 1, "status": "FAILED", "reason_code": "ATTACHMENT_TOO_LARGE"},
            {"kind": "ATTACHMENT", "ordinal": 2, "status": "CANCELLED", "reason_code": "NOT_ATTEMPTED"},
        ],
    )
    refs = (_artifact(), _artifact())
    console = FakeConsoleClient()
    async with _client(ChannelRegistry(), streams, resolver=_Files(refs), console=console) as client:
        response = await client.post(DELIVERIES_URL, json=_files_body(refs, text="result"))

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["accepted"] is False and data["delivered"] is False
    assert data["outcome"] == "FAILED"
    assert [(item["kind"], item["ordinal"], item["status"]) for item in data["parts"]] == [
        ("TEXT", 0, "DELIVERED"),
        ("ATTACHMENT", 1, "FAILED"),
        ("ATTACHMENT", 2, "CANCELLED"),
    ]
    assert [(row.artifact_id, row.outcome, row.reason_code) for row, _ in console.delivery_audit_calls] == [
        (refs[0].artifact_id, "FAILED", "ATTACHMENT_TOO_LARGE"),
        (refs[1].artifact_id, "CANCELLED", "NOT_ATTEMPTED"),
    ]


@pytest.mark.parametrize(
    ("status", "expected_outcome"),
    [("DELIVERED", None), ("UNKNOWN", "UNKNOWN")],
)
async def test_gateway_success_and_unknown_envelopes_keep_parts(
    status: str, expected_outcome: str | None
) -> None:
    streams = _Streams(
        status=status,
        parts=[{"kind": "TEXT", "ordinal": 0, "status": "DELIVERED"}],
    )
    async with _client(ChannelRegistry(), streams) as client:
        response = await client.post(DELIVERIES_URL, json=_body())

    assert response.status_code == 200
    data = response.json()["data"]
    assert data.get("outcome") == expected_outcome
    assert data["parts"] == [{"kind": "TEXT", "ordinal": 0, "status": "DELIVERED", "reason_code": None}]


async def test_stream_enqueue_lost_acknowledgement_is_unknown_and_keeps_dedupe() -> None:
    import redis.exceptions as redis_exceptions

    class _LostAckRedis:
        def __init__(self) -> None:
            self.xadd_calls = 0

        async def xadd(self, *args: Any, **kwargs: Any) -> str:
            self.xadd_calls += 1
            raise redis_exceptions.TimeoutError("xadd acknowledgement lost")

    client = _LostAckRedis()
    streams = DeliveryStreams(client)  # type: ignore[arg-type]
    dedupe = InMemoryDedupeStore()
    body = _body()
    async with _client(ChannelRegistry(), streams, dedupe=dedupe) as client_http:
        response = await client_http.post(DELIVERIES_URL, json=body)

    assert client.xadd_calls == 1
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["accepted"] is False and data["delivered"] is False
    assert data["outcome"] == "UNKNOWN"
    assert data["error_code"] == "DELIVERY_OUTCOME_UNKNOWN"
    assert await dedupe.exists(f"muad:delivery:dedupe:{body['delivery_key']}") is True


async def test_stream_enqueue_definite_redis_rejection_is_not_sent() -> None:
    import redis.exceptions as redis_exceptions

    class _RejectingRedis:
        async def xadd(self, *args: Any, **kwargs: Any) -> str:
            raise redis_exceptions.ResponseError("WRONGTYPE")

    streams = DeliveryStreams(_RejectingRedis())  # type: ignore[arg-type]
    dedupe = InMemoryDedupeStore()
    body = _body()
    async with _client(ChannelRegistry(), streams, dedupe=dedupe) as client_http:
        response = await client_http.post(DELIVERIES_URL, json=body)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["outcome"] == "NOT_SENT"
    assert data["error_code"] == "DELIVERY_STREAM_UNAVAILABLE"
    assert await dedupe.exists(f"muad:delivery:dedupe:{body['delivery_key']}") is False


async def test_stream_enqueue_connection_failure_is_not_sent() -> None:
    import redis.exceptions as redis_exceptions

    class _RefusingRedis:
        async def xadd(self, *args: Any, **kwargs: Any) -> str:
            raise redis_exceptions.ConnectionError("connection refused")

    streams = DeliveryStreams(_RefusingRedis())  # type: ignore[arg-type]
    dedupe = InMemoryDedupeStore()
    body = _body()
    async with _client(ChannelRegistry(), streams, dedupe=dedupe) as client_http:
        response = await client_http.post(DELIVERIES_URL, json=body)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["accepted"] is False and data["delivered"] is False
    assert data["outcome"] == "NOT_SENT"
    assert data["error_code"] == "DELIVERY_STREAM_UNAVAILABLE"
    assert await dedupe.exists(f"muad:delivery:dedupe:{body['delivery_key']}") is False


async def test_connector_identity_conflict_releases_only_own_marker_before_audit() -> None:
    ref = _artifact()
    body = _artifact_body(ref)
    streams = _Streams(status="FAILED", code="IDEMPOTENCY_MISMATCH")
    console = FakeConsoleClient()
    store = InMemoryDedupeStore()
    async with _client(
        ChannelRegistry(), streams, dedupe=store, resolver=_Resolver(ref), console=console
    ) as client:
        conflict = await client.post(DELIVERIES_URL, json=body)
        assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_MISMATCH"
        assert not console.delivery_audit_calls
        assert not await store.exists(f"muad:delivery:dedupe:{body['delivery_key']}")


async def test_ordered_delivery_replay_and_command_identity() -> None:
    from muad_message_delivery import delivery_fingerprint

    a, b = _artifact(), _artifact()
    body = _files_body((a, b))
    streams = _Streams(parts=[
        {"kind": "ATTACHMENT", "ordinal": n, "status": "DELIVERED"} for n in (1, 2)
    ])
    async with _client(
        ChannelRegistry(), streams, dedupe=InMemoryDedupeStore(), resolver=_Files((a, b))
    ) as client:
        initial = await client.post(DELIVERIES_URL, json=body)
        assert initial.json()["data"]["delivered"]
        assert delivery_fingerprint(DeliveryRequest.model_validate(body)) == delivery_fingerprint(
            streams.commands[0]
        )
        retry = await client.post(DELIVERIES_URL, json={**body, "file_only": False})
        assert retry.json()["data"]["deduplicated"]
        assert retry.json()["data"]["parts"] == initial.json()["data"]["parts"]
        for change in ({"file_only": True}, {"message_id": "different"}):
            assert (await client.post(DELIVERIES_URL, json={**body, **change})).status_code == 409
        body["message"]["attachments"].reverse()
        assert (await client.post(DELIVERIES_URL, json=body)).status_code == 409
    assert len(streams.commands) == 1


@pytest.mark.parametrize("delta", [
    "delivered:!", "delivered:{}", "delivered:[]", "bad", {"accepted": 1},
    {"delivered": "true"}, {"error_code": []}, {"outcome": "BROKEN"},
    {"fallback_url": "javascript:bad", "outcome": "DEGRADED"},
    {"fallback_url": 1}, {"ordered_fingerprint": None}, {"parts": None},
    {"parts": [{"kind": "ATTACHMENT", "ordinal": 1, "status": "DELIVERED"}]},
])
async def test_corrupt_delivery_replay_returns_unknown(delta: str | dict[str, object]) -> None:
    from muad_im_gateway.infrastructure.dedupe import DELIVERED_PREFIX, delivered_value

    body, store, streams = _body(), InMemoryDedupeStore(), _Streams()
    key = f"muad:delivery:dedupe:{body['delivery_key']}"
    async with _client(ChannelRegistry(), streams, dedupe=store) as client:
        assert (await client.post(DELIVERIES_URL, json=body)).status_code == 200
        raw = await store.get_value(key)
        assert raw is not None
        record = json.loads(raw.removeprefix(DELIVERED_PREFIX))
        bad = delta if isinstance(delta, str) else delivered_value({**record, **delta})
        damaged = InMemoryDedupeStore()
        owner = await damaged.reserve(key, 10)
        assert owner and await damaged.mark(key, owner, bad, 10)
        app.dependency_overrides[get_dedupe_store] = lambda: damaged
        response = await client.post(DELIVERIES_URL, json=body)
    assert response.json()["data"]["outcome"] == "UNKNOWN"
    assert not response.json()["data"]["delivered"] and len(streams.commands) == 1


async def test_marker_replaced_during_resolution_cannot_send_or_overwrite() -> None:
    store, streams, ref = InMemoryDedupeStore(), _Streams(), _artifact()
    body = _artifact_body(ref)
    key = f"muad:delivery:dedupe:{body['delivery_key']}"

    class ReplacingResolver(_Resolver):
        async def resolve(self, artifact_id: uuid.UUID, *, tenant_id: str) -> AttachmentRef:
            from muad_im_gateway.infrastructure.dedupe import IN_FLIGHT_PREFIX

            pending = await store.get_value(key)
            assert pending and await store.release(key, pending.removeprefix(IN_FLIGHT_PREFIX))
            owner = await store.reserve(key, 60)
            assert owner and await store.mark(key, owner, "replacement", 60)
            return ref

    async with _client(
        ChannelRegistry(), streams, dedupe=store, resolver=ReplacingResolver()
    ) as client:
        response = await client.post(DELIVERIES_URL, json=body)
    assert response.json()["data"]["outcome"] == "UNKNOWN"
    assert not streams.commands and await store.get_value(key) == "replacement"


@pytest.mark.parametrize("field", ["artifact_id", "checksum", "version", "storage_key"])
async def test_resolved_artifact_cannot_change_frozen_identity(field: str) -> None:
    ref = _artifact().model_copy(update={"version": 1})
    changed = {"artifact_id": uuid.uuid4(), "checksum": "changed", "version": 2, "storage_key": "other"}
    resolver = _Resolver(ref.model_copy(update={field: changed[field]}))
    store, streams, body = InMemoryDedupeStore(), _Streams(), _artifact_body(ref)
    async with _client(ChannelRegistry(), streams, resolver=resolver, dedupe=store) as client:
        rejected = await client.post(DELIVERIES_URL, json=body)
    assert rejected.status_code == 404 and rejected.json()["code"] == "COMMON_NOT_FOUND"
    assert not streams.commands and not await store.exists(f"muad:delivery:dedupe:{body['delivery_key']}")


@pytest.mark.parametrize("status", [401, 403, 404, 409, 429, 503, 200])
async def test_http_resolution_rejects_denial_and_retries_only_unavailable(status: int) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Tenant-Id"] == GATEWAY_TENANT
        return httpx.Response(status, json={"code": "0", "data": {"invalid": True}})

    store, streams, body = InMemoryDedupeStore(), _Streams(), _artifact_body(_artifact())
    async with AsyncClient(transport=httpx.MockTransport(reply)) as http:
        resolver = HttpArtifactResolver("http://runtime", client=http)
        async with _client(ChannelRegistry(), streams, resolver=resolver, dedupe=store) as client:
            result = await client.post(DELIVERIES_URL, json=body)
    if status in (401, 403, 404, 409):
        assert result.status_code == 404 and result.json()["code"] == "COMMON_NOT_FOUND"
    else:
        assert result.status_code == 200 and result.json()["data"]["outcome"] == "NOT_SENT"
    assert not streams.commands and not await store.exists(f"muad:delivery:dedupe:{body['delivery_key']}")


async def _cancel_pending_post(
    client: AsyncClient, body: dict[str, object], entered: asyncio.Event
) -> None:
    """Cancel from the request owner after the chosen I/O operation has started."""
    task = asyncio.create_task(client.post(DELIVERIES_URL, json=body))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("race", ["normal", "replaced", "release_error", "cancel"])
async def test_ownership_and_cancellation_at_resolution(race: str) -> None:
    class CountRelease(InMemoryDedupeStore):
        releases = 0

        async def release(self, key: str, owner: str) -> bool:
            self.releases += 1
            if race == "release_error":
                raise DedupeStoreError("disconnected")
            return await super().release(key, owner)

    entered = asyncio.Event()
    clock = 0
    store = CountRelease(clock=lambda: clock)
    body, streams = _artifact_body(_artifact()), _Streams()
    key = f"muad:delivery:dedupe:{body['delivery_key']}"

    class Interrupted(_Resolver):
        async def resolve(self, artifact_id: uuid.UUID, *, tenant_id: str) -> AttachmentRef:
            nonlocal clock
            if race == "replaced":
                clock += 3600
                owner = await store.reserve(key, 60)
                assert owner and await store.mark(key, owner, "replacement", 60)
            if race == "cancel":
                entered.set()
                await asyncio.Future[None]()
            raise ArtifactResolveError("http_503")

    async with _client(ChannelRegistry(), streams, resolver=Interrupted(), dedupe=store) as client:
        if race == "cancel":
            await _cancel_pending_post(client, body, entered)
        else:
            result = await client.post(DELIVERIES_URL, json=body)
            expected = "NOT_SENT" if race == "normal" else "UNKNOWN"
            assert result.json()["data"]["outcome"] == expected
    assert store.releases == 1 and not streams.commands
    if race == "replaced":
        assert await store.get_value(key) == "replacement"
    else:
        assert await store.exists(key) == (race == "release_error")


async def test_cancel_while_waiting_for_result_keeps_uncertain_delivery() -> None:
    entered = asyncio.Event()

    class CancelAfterEnqueue(_Streams):
        async def await_result(
            self, command_id: uuid.UUID, *, timeout_sec: float
        ) -> dict[str, object] | None:
            entered.set()
            return await asyncio.Future[None]()

    store, streams, ref = InMemoryDedupeStore(), CancelAfterEnqueue(), _artifact()
    body = _artifact_body(ref)
    async with _client(ChannelRegistry(), streams, resolver=_Resolver(ref), dedupe=store) as client:
        await _cancel_pending_post(client, body, entered)
        replay = await client.post(DELIVERIES_URL, json=body)
    data = replay.json()["data"]
    assert data["outcome"] == "UNKNOWN" and data["deduplicated"]
    assert len(streams.commands) == 1


def _artifact_api(factory: SessionFactory, fail_at: int) -> FastAPI:
    runtime = FastAPI()
    install_api_foundation(runtime)
    runtime.include_router(artifacts_router)
    calls = 0

    async def session() -> AsyncIterator[AsyncSession]:
        async with factory() as db:
            yield db

    runtime.dependency_overrides[get_session] = session

    @runtime.middleware("http")
    async def interrupt(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        nonlocal calls
        calls += 1
        if calls == fail_at:
            return Response(status_code=503)
        return await call_next(request)

    return runtime


async def _queue_files(
    factory: SessionFactory, route: DeliveryRouteInput, refs: tuple[AttachmentRef, ...]
) -> uuid.UUID:
    task = uuid.uuid4()
    async with factory.begin() as session:
        for ref in refs:
            session.add(Artifact(
                id=ref.artifact_id, tenant_id=GATEWAY_TENANT, task_id=task, artifact_type="OUTPUT",
                media_type=ref.media_type, size=ref.size, storage_key=ref.storage_key,
                checksum=ref.checksum, metadata_json={"kind": ref.kind},
            ))
        row = await enqueue_message_delivery(
            session, tenant_id=GATEWAY_TENANT, owner_type="TASK", owner_id=task,
            message_key=f"execution:{task}:final", kind="TASK_RESULT", route=route,
            payload=MessageDeliveryPayload(attachments=refs),
        )
        return row.id


_Receipt = Literal["DELIVERED", "FAILED", "UNKNOWN"]


async def _receive_one(redis: Redis, key: str, outcome: _Receipt) -> DeliveryCommand:
    entries = await redis.xread({key: "0-0"}, count=1, block=3000)
    assert entries
    command = DeliveryCommand.model_validate_json(entries[0][1][0][1]["event"])
    if outcome != "UNKNOWN":
        parts = [
            {"kind": "ATTACHMENT", "ordinal": n, "status": outcome}
            for n in range(1, len(command.attachments) + 1)
        ]
        result = {"status": outcome, "parts": parts, "route_key": "test:route"}
        await redis.set(command_result_key(command.command_id), json.dumps(result), ex=30)
    return command


async def _check_backoff(
    pump: MessageDeliveryPump, factory: SessionFactory, row_id: uuid.UUID
) -> None:
    assert await pump.run_once() == 1
    await pump.drain()
    async with factory.begin() as session:
        row = await session.get(MessageDelivery, row_id)
        assert row and row.status == "PENDING" and row.attempt_count == 1
        assert row.delivery_result["outcome"] == "NOT_SENT" and row.lease_until is None
        assert row.next_attempt_at > row.update_time
        assert await pump.claim_due(limit=1) == []
        row.next_attempt_at = sa.func.statement_timestamp()


@pytest.mark.integration
@pytest.mark.parametrize(("fail_at", "expected"), [
    (1, "DELIVERED"), (2, "DELIVERED"), (0, "UNKNOWN"), (0, "FAILED"),
])
async def test_runtime_pump_retries_only_before_publication(
    async_tool_datastore: dict[str, str], fail_at: int, expected: _Receipt
) -> None:
    engine = create_async_engine(async_tool_datastore["database_url"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = Redis.from_url(async_tool_datastore["redis_url"], decode_responses=True)
    refs = tuple(_artifact() for _ in range(3))
    route = DeliveryRouteInput(channel="WECOM", bot_id=uuid.uuid4().hex, external_user_id="test")
    key = outbound_stream_key_for(GATEWAY_TENANT, route.bot_id)
    try:
        row_id = await _queue_files(factory, route, refs)
        async with (
            serve(_artifact_api(factory, fail_at)) as url,
            aclosing(HttpArtifactResolver(url, service_token=INTERNAL_TOKEN)) as resolver,
            _client(ChannelRegistry(), DeliveryStreams(redis), dedupe=RedisDedupeStore(redis),
                    resolver=resolver, wait_sec=0.1 if expected == "UNKNOWN" else 1.0) as gateway,
        ):
            pump = MessageDeliveryPump(
                lambda: factory, MessageDeliveryService(lambda: factory, DeliveryPolicy(30, 30)),
                GatewayMessageDeliverySender(GatewayDeliveryClient("http://gateway", client=gateway)),
                DeliveryPumpPolicy(1, 4, 5, 0.1, 1, 1, 2, 3),
            )
            if fail_at:
                await _check_backoff(pump, factory, row_id)
                assert await redis.xlen(key) == 0
            async with asyncio.TaskGroup() as group:
                receipt = group.create_task(_receive_one(redis, key, expected))
                assert await pump.run_once() == 1
                await pump.drain()
            assert await pump.run_once() == 0 and await redis.xlen(key) == 1
            command = receipt.result()
            assert [ref.artifact_id for ref in command.attachments] == [r.artifact_id for r in refs]
        async with factory() as session:
            row = await session.get(MessageDelivery, row_id)
            assert row and (row.message_key, row.target_key) == (command.delivery_key, command.target_key)
            assert row.message_key == f"execution:{row.owner_id}:final"
            attempts = list(await session.scalars(sa.select(MessageDeliveryAttempt.status).where(
                MessageDeliveryAttempt.delivery_id == row_id
            ).order_by(MessageDeliveryAttempt.attempt_no)))
            assert attempts == (["PENDING", expected] if fail_at else [expected])
            assert row.status == attempts[-1]
    finally:
        await redis.aclose()
        await engine.dispose()


@pytest.mark.parametrize(("status", "parts", "expected"), [
    ("DELIVERED", [(2, "DELIVERED"), (1, "DELIVERED")], ["DELIVERED", "DELIVERED"]),
    ("DELIVERED", [(1, "DELIVERED"), (3, "DELIVERED")], ["DELIVERED", "UNKNOWN"]),
    ("FAILED", [(2, "FAILED")], ["UNKNOWN", "FAILED"]),
    ("DELIVERED", [], ["UNKNOWN", "UNKNOWN"]),
    ("FAILED", [(1, "DELIVERED"), (2, "FAILED"), (2, "DELIVERED")], ["DELIVERED", "UNKNOWN"]),
])
async def test_invalid_stream_parts_never_claim_success_or_drop_identifiable_evidence(
    status: str, parts: list[tuple[int, str]], expected: list[str]
) -> None:
    refs = (_artifact(), _artifact())
    body, console = _files_body(refs), FakeConsoleClient()
    streams = _Streams(status=status, parts=[
        {"kind": "ATTACHMENT", "ordinal": index, "status": item} for index, item in parts
    ])
    async with _client(
        ChannelRegistry(), streams, dedupe=InMemoryDedupeStore(), resolver=_Files(refs), console=console,
    ) as client:
        initial = (await client.post(DELIVERIES_URL, json=body)).json()["data"]
        replay = (await client.post(DELIVERIES_URL, json=body)).json()["data"]
    assert not initial["delivered"] and initial["outcome"] == "UNKNOWN"
    assert [item["status"] for item in initial["parts"]] == expected
    assert initial["parts"] == replay["parts"] and replay["deduplicated"]
    assert [(row.artifact_id, row.outcome) for row, _ in console.delivery_audit_calls] == [
        (ref.artifact_id, item) for ref, item in zip(refs, expected, strict=True)
    ]
    assert len(streams.commands) == 1


async def test_unidentified_attachment_keeps_ordinal_and_cannot_bypass_ownership() -> None:
    from muad_im_gateway.api.delivery import _audit_delivery, _stream_envelope

    refs = (_artifact().model_copy(update={"artifact_id": None}), _artifact())
    console, streams = FakeConsoleClient(), _Streams()
    body = _files_body(refs)
    request = DeliveryRequest.model_validate(body)
    receipt = _stream_envelope(request, {"status": "FAILED", "parts": [
        {"kind": "ATTACHMENT", "ordinal": 1, "status": "DELIVERED"},
        {"kind": "ATTACHMENT", "ordinal": 2, "status": "FAILED", "reason_code": "REJECTED"},
    ]})
    await _audit_delivery(console, request, receipt, route_key="real-route", trace_id="")
    [(row, tenant)] = console.delivery_audit_calls
    assert (tenant, row.artifact_id, row.outcome) == (GATEWAY_TENANT, refs[1].artifact_id, "FAILED")
    async with _client(ChannelRegistry(), streams, resolver=_Files(refs), console=console) as client:
        assert (await client.post(DELIVERIES_URL, json=body)).status_code == 404
    assert not streams.commands and len(console.delivery_audit_calls) == 1


def _audit_api(factory: SessionFactory) -> FastAPI:
    console = FastAPI()
    install_api_foundation(console)
    console.include_router(internal_channel.router)

    async def session() -> AsyncIterator[AsyncSession]:
        async with factory.begin() as db:
            yield db

    console.dependency_overrides[internal_channel.get_session] = session
    return console


class _LiveAudit(FakeConsoleClient):
    def __init__(self, console: ConsoleClient) -> None:
        super().__init__()
        self.console = console

    async def delivery_audit(self, request: ArtifactDeliveryAuditRequest, tenant_id: str) -> None:
        await self.console.delivery_audit(request, tenant_id)
        await super().delivery_audit(request, tenant_id)


class _RecordingFiles(RecordingChannel):
    fail_at: int = 0
    route = "adapter-route"

    def route_key(self, route: DeliveryRouteInput) -> str:
        return self.route

    async def deliver_artifact_with_target(
        self, route: DeliveryRouteInput, artifact: AttachmentRef, *, tenant_id: str,
        run_id: str | None, reply_ref: str | None, file_only: bool = False,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[str, str | None]:
        if self.fail_at and len(self.artifacts or ()) + 1 == self.fail_at:
            raise SendRejected("REJECTED")
        return await super().deliver_artifact_with_target(
            route, artifact, tenant_id=tenant_id, run_id=run_id, reply_ref=reply_ref,
            file_only=file_only, before_send=before_send,
        )


@asynccontextmanager
async def _live_delivery(
    factory: SessionFactory, redis: Redis, channel: _RecordingFiles, *, wait_sec: float = 2.0,
) -> AsyncIterator[tuple[AsyncClient, CommandExecutor, _LiveAudit]]:
    leases = RedisLeaseManager(redis, owner_id=uuid.uuid4().hex, ttl_sec=60)
    lease = await leases.acquire(GATEWAY_TENANT, channel.bot)
    assert lease
    executor = CommandExecutor(
        adapter=channel, leases=leases, replies=ReplyStore(redis), owner_id=leases.owner_id,
    )
    try:
        async with (
            serve(_artifact_api(factory, 0)) as url,
            aclosing(HttpArtifactResolver(url, service_token=INTERNAL_TOKEN)) as resolver,
            serve(_audit_api(factory)) as console_url,
            aclosing(ConsoleClient(console_url, service_token=INTERNAL_TOKEN)) as console,
        ):
            audit = _LiveAudit(console)
            async with (
                _client(ChannelRegistry(), DeliveryStreams(redis), dedupe=RedisDedupeStore(redis),
                        resolver=resolver, console=audit, wait_sec=wait_sec),
                serve(app) as gateway_url,
                AsyncClient(base_url=gateway_url, headers=SERVICE_HEADERS) as gateway,
            ):
                yield gateway, executor, audit
    finally:
        await leases.release(lease)


@pytest.mark.integration
@pytest.mark.parametrize("evicted", [False, True])
async def test_late_confirmation_uses_original_command_without_resending(
    async_tool_datastore: dict[str, str], evicted: bool,
) -> None:
    engine = create_async_engine(async_tool_datastore["database_url"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    channel, ref = _RecordingFiles(bot=uuid.uuid4().hex), _artifact()
    route = DeliveryRouteInput(channel="WECOM", bot_id=channel.bot, external_user_id="receiver")
    target = delivery_target_key(route)
    body = _artifact_body(ref) | {
        "route": route.model_dump(mode="json"), "target_key": target,
        "delivery_attempt_id": str(uuid.uuid4()), "delivery_epoch": 1, "file_only": True,
    }
    key = outbound_stream_key_for(GATEWAY_TENANT, channel.bot)
    marker = f"muad:delivery:dedupe:{body['delivery_key']}:{target}"
    try:
        await _queue_files(factory, route, (ref,))
        async with (
            Redis.from_url(async_tool_datastore["redis_url"], decode_responses=True) as redis,
            _live_delivery(factory, redis, channel, wait_sec=0.05) as (gateway, executor, audit),
        ):
            initial = await gateway.post(DELIVERIES_URL, json=body)
            assert initial.json()["data"]["outcome"] == "UNKNOWN"
            assert (await gateway.post(RECEIPT_URL, json=body)).json()["data"]["outcome"] == "UNKNOWN"
            command = await _receive_one(redis, key, "UNKNOWN")
            assert (await executor.execute(command)).status == "DELIVERED"
            if evicted:
                assert await redis.delete(marker)
            else:
                await _reject_conflicting_receipts(gateway, redis, body, marker)
            confirmed = (await gateway.post(RECEIPT_URL, json=body)).json()["data"]
            assert confirmed["delivered"] and confirmed["parts"][0]["status"] == "DELIVERED"
            assert (await gateway.post(RECEIPT_URL, json=body)).json()["data"] == confirmed
            replay = (await gateway.post(DELIVERIES_URL, json=body)).json()["data"]
            assert replay["delivered"] and replay["deduplicated"]
            assert len(audit.delivery_audit_calls) == len(channel.artifacts or ()) == 1
            assert await redis.xlen(key) == 1
    finally:
        await engine.dispose()


async def _reject_conflicting_receipts(
    gateway: AsyncClient, redis: Redis, body: dict[str, object], marker: str,
) -> None:
    from muad_im_gateway.api.delivery import _confirm_receipt

    original = await redis.get(marker)
    assert original
    request = DeliveryRequest.model_validate(body)
    receipt = ReplyStore.delivery_key(GATEWAY_TENANT, request.delivery_key, request.target_key)
    record = await redis.hgetall(receipt)
    for field, value in (("delivery_attempt_id", str(uuid.uuid4())), ("delivery_epoch", "2"),
                         ("dispatched", "0"), ("phase", "intent"), ("parts", "[]"),
                         ("ordered_fingerprint", "a" * 64)):
        outcome = await _confirm_receipt(request, {**record, field: value},
                                         InMemoryDedupeStore(), FakeConsoleClient())
        assert outcome.outcome == "UNKNOWN"
    await redis.hset(receipt, "delivery_command_id", str(uuid.uuid4()))
    assert (await gateway.post(RECEIPT_URL, json=body)).json()["data"]["outcome"] == "UNKNOWN"
    await redis.hset(receipt, "delivery_command_id", record["delivery_command_id"])
    assert await redis.get(marker) == original
    await redis.set(marker, "in-flight:newer")
    assert (await gateway.post(RECEIPT_URL, json=body)).json()["data"]["outcome"] == "UNKNOWN"
    assert await redis.get(marker) == "in-flight:newer"
    await redis.set(marker, original)


async def _post_and_execute(
    redis: Redis, executor: CommandExecutor, client: AsyncClient, body: dict[str, Any]
) -> tuple[httpx.Response, DeliveryCommand]:
    stream = outbound_stream_key_for(GATEWAY_TENANT, body["route"]["bot_id"])

    async def receive() -> DeliveryCommand:
        entries = await redis.xread({stream: "0-0"}, count=1, block=3000)
        assert entries
        entry, fields = entries[0][1][0]
        command = DeliveryCommand.model_validate_json(fields["event"])
        result = await executor.execute(command)
        await redis.set(command_result_key(command.command_id), json.dumps(result.payload()), ex=30)
        await redis.xdel(stream, entry)
        return command

    async with asyncio.TaskGroup() as group:
        received = group.create_task(receive())
        response = await client.post(DELIVERIES_URL, json=body)
    return response, received.result()


@pytest.mark.integration
@pytest.mark.parametrize("failed", [False, True])
async def test_replay_audits_original_route_only(
    async_tool_datastore: dict[str, str], failed: bool,
) -> None:
    engine = create_async_engine(async_tool_datastore["database_url"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    channel = _RecordingFiles(bot=uuid.uuid4().hex)
    channel.fail_at = 2 if failed else 0
    first, second, other = (_artifact() for _ in range(3))
    route = DeliveryRouteInput(channel="WECOM", bot_id=channel.bot, external_user_id="receiver")
    body = _files_body((first, second), text="result")
    body["route"] = route.model_dump(mode="json")
    marker = f"muad:delivery:dedupe:{body['delivery_key']}"
    receipt_key = ReplyStore.delivery_key(GATEWAY_TENANT, body["delivery_key"])
    expected = ["DELIVERED", "FAILED" if failed else "DELIVERED"]
    try:
        await _queue_files(factory, route, (first, second, other))
        async with (
            Redis.from_url(async_tool_datastore["redis_url"], decode_responses=True) as redis,
            _live_delivery(factory, redis, channel) as (gateway, executor, audit),
        ):
            initial, command = await _post_and_execute(redis, executor, gateway, body)
            data = initial.raise_for_status().json()["data"]
            assert [p["status"] for p in data["parts"]] == ["DELIVERED", *expected]
            assert data["delivered"] == (not failed)
            original = await redis.hgetall(receipt_key)
            channel.route = "replacement-route"
            assert await redis.delete(marker)
            replay, changed = await _post_and_execute(redis, executor, gateway, body)
            assert changed.command_id != command.command_id and replay.json()["data"] == data
            assert await redis.delete(marker)
            await _assert_changed_receipt_blocked(redis, gateway, executor, body, (first, second, other))
            assert await redis.hgetall(receipt_key) == original and not await redis.exists(marker)
            await redis.hdel(receipt_key, "ordered_fingerprint")
            uncertain, _ = await _post_and_execute(redis, executor, gateway, body)
            assert uncertain.json()["data"]["outcome"] == "UNKNOWN"
            assert len(audit.delivery_audit_calls) == 4
            assert channel.actives == ["result"]
            received = [ref.artifact_id for ref, _ in channel.artifacts or ()]
            assert received == [first.artifact_id, second.artifact_id][:1 if failed else 2]
        async with factory() as session:
            rows = list(await session.scalars(sa.select(ArtifactDeliveryAudit).where(
                ArtifactDeliveryAudit.tenant_id == GATEWAY_TENANT,
                ArtifactDeliveryAudit.delivery_key == body["delivery_key"],
            )))
            assert len(rows) == 2 and {row.route_key for row in rows} == {"adapter-route"}
            assert {row.artifact_id: row.outcome for row in rows} == {
                first.artifact_id: expected[0], second.artifact_id: expected[1],
            }
    finally:
        await engine.dispose()


async def _assert_changed_receipt_blocked(
    redis: Redis, client: AsyncClient, executor: CommandExecutor,
    body: dict[str, Any], refs: tuple[AttachmentRef, AttachmentRef, AttachmentRef],
) -> None:
    first, second, other = refs
    for changed in ((second, first), (first, other)):
        swapped = {**body, "message": _files_body(changed, text="result")["message"]}
        response, _ = await _post_and_execute(redis, executor, client, swapped)
        assert response.status_code == 409 and response.json()["code"] == "IDEMPOTENCY_MISMATCH"


@pytest.mark.parametrize("where", ["file", "audit"])
async def test_local_cancellation_keeps_confirmed_parts_without_resending(where: str) -> None:
    from muad_im_gateway.channels.base import ArtifactDeliveryOutcome

    from tests.gateway.test_artifact_delivery import _ArtifactAdapter

    entered = asyncio.Event()

    class Paused(_ArtifactAdapter):
        async def deliver_artifact(
            self, route: DeliveryRouteInput, artifact: AttachmentRef, *, tenant_id: str,
            run_id: str | None = None, file_only: bool = False,
        ) -> ArtifactDeliveryOutcome:
            if where == "file" and self.received:
                entered.set()
                await asyncio.Future[None]()
            return await super().deliver_artifact(
                route, artifact, tenant_id=tenant_id, run_id=run_id, file_only=file_only,
            )

    class PausedAudit(FakeConsoleClient):
        async def delivery_audit(self, request: ArtifactDeliveryAuditRequest, tenant_id: str) -> None:
            if where == "audit":
                entered.set()
                await asyncio.Future[None]()
            await super().delivery_audit(request, tenant_id)

    registry = ChannelRegistry()
    adapter = Paused(ArtifactDeliveryOutcome(outcome="DELIVERED"))
    registry.register(adapter)
    files = (_artifact(), _artifact(), _artifact())
    body, console = _files_body(files, text="result"), PausedAudit()
    async with _client(
        registry, _Streams(), resolver=_Files(files), dedupe=InMemoryDedupeStore(), console=console,
    ) as client:
        await _cancel_pending_post(client, body, entered)
        retry = (await client.post(DELIVERIES_URL, json=body)).json()["data"]
    assert retry["deduplicated"] and len(adapter.sent) == 1
    assert len(adapter.received) == (1 if where == "file" else 3)
    expected = ["DELIVERED", "UNKNOWN", "CANCELLED"] if where == "file" else ["DELIVERED"] * 3
    assert [p["status"] for p in retry["parts"]] == ["DELIVERED", *expected]
    if where == "file":
        assert [row.outcome for row, _ in console.delivery_audit_calls] == expected


@pytest.mark.parametrize(("status", "link", "expected"), [
    ("DELIVERED", None, "DELIVERED"),
    ("DEGRADED", "https://example.invalid/link", "DEGRADED"),
    ("DEGRADED", None, "UNKNOWN"),
    ("DEGRADED", "javascript:bad", "UNKNOWN"),
    ("CANCELLED", None, "CANCELLED"),
    ("UNKNOWN", None, "UNKNOWN"),
])
async def test_standalone_receipt_keeps_its_explicit_evidence_and_never_resends(
    status: str, link: str | None, expected: str,
) -> None:
    ref = _artifact()
    streams = _Streams(status=status, fallback_url=link)
    console, body = FakeConsoleClient(), _artifact_body(ref)
    async with _client(
        ChannelRegistry(), streams, resolver=_Resolver(ref), console=console, dedupe=InMemoryDedupeStore(),
    ) as client:
        data = (await client.post(DELIVERIES_URL, json=body)).json()["data"]
        retry = (await client.post(DELIVERIES_URL, json=body)).json()["data"]
    assert len(streams.commands) == 1 and retry["deduplicated"]
    assert data.get("outcome", "DELIVERED") == retry.get("outcome", "DELIVERED") == expected
    assert data.get("fallback_url") == (link if expected == "DEGRADED" else None)
    assert data["delivered"] == (expected in ("DELIVERED", "DEGRADED"))
    assert [row.outcome for row, _ in console.delivery_audit_calls] == [expected]
