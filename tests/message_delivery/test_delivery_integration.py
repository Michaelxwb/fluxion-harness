"""TASK-015: real HTTP receiver + real PostgreSQL around the unified delivery facts."""

from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import sqlalchemy as sa
from agent_worker.conftest import TenantContext
from muad_agent_runtime.application.message_delivery import (
    MESSAGE_FAILED,
    MessageDeliveryPayload,
    MessageDeliveryService,
    enqueue_message_delivery,
)
from muad_agent_runtime.application.message_delivery_pump import (
    DeliveryPumpPolicy,
    GatewayMessageDeliverySender,
    MessageDeliveryPump,
)
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.gateway_delivery_client import GatewayDeliveryClient
from muad_agent_runtime.infrastructure.models.runtime import (
    MessageDelivery,
    MessageDeliveryAttempt,
)
from muad_common import SharedSettings
from muad_contracts import AttachmentRef, DeliveryRouteInput, delivery_target_key
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


class _Receiver:
    """Countable loopback HTTP receiver: one scripted envelope per request."""

    def __init__(self, envelope: dict[str, Any]) -> None:
        self.envelope = envelope
        self.requests: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __enter__(self) -> _Receiver:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - stdlib handler
                length = int(self.headers.get("Content-Length") or "0")
                receiver.requests.append(json.loads(self.rfile.read(length) or b"{}"))
                body = json.dumps(receiver.envelope).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                return

        return Handler


def _route() -> DeliveryRouteInput:
    return DeliveryRouteInput(
        channel="WECOM", bot_id="bench-bot", external_user_id="bench-user"
    )


async def _seed(
    factory: async_sessionmaker[AsyncSession], tenant: TenantContext
) -> uuid.UUID:
    owner = uuid.uuid4()
    key = f"execution:{owner}:final"
    async with factory() as session, session.begin():
        receipt = await enqueue_message_delivery(
            session,
            tenant_id=tenant.tenant_id,
            owner_type="TASK",
            owner_id=owner,
            message_key=key,
            kind="TASK_RESULT",
            route=_route(),
            payload=MessageDeliveryPayload(
                text="正文",
                attachments=(
                    AttachmentRef(
                        storage_key="reports/a.pdf",
                        kind="DOCUMENT",
                        media_type="application/pdf",
                        size=10,
                        filename="a.pdf",
                        checksum="sha256:" + "a" * 64,
                        artifact_id=uuid.uuid4(),
                    ),
                ),
            ),
            agent_id=uuid.uuid4(),
            platform_user_id=uuid.uuid4(),
        )
    return receipt.id


async def _state(
    factory: async_sessionmaker[AsyncSession], delivery_id: uuid.UUID
) -> tuple[MessageDelivery, list[MessageDeliveryAttempt]]:
    async with factory() as session:
        row = await session.get(MessageDelivery, delivery_id)
        assert row is not None
        attempts = list(
            await session.scalars(
                sa.select(MessageDeliveryAttempt).where(
                    MessageDeliveryAttempt.delivery_id == delivery_id
                )
            )
        )
    return row, attempts


async def test_partial_failure_is_one_attempt_and_never_resent(
    tenant: TenantContext,
) -> None:
    await runtime_db.dispose_engine()
    try:
        factory = runtime_db.get_session_factory()
        delivery_id = await _seed(factory, tenant)
        envelope = {
            "code": "0",
            "data": {
                "accepted": False,
                "delivered": False,
                "deduplicated": False,
                "outcome": "FAILED",
                "parts": [
                    {"kind": "TEXT", "ordinal": 0, "status": "DELIVERED"},
                    {"kind": "ATTACHMENT", "ordinal": 1, "status": "CANCELLED"},
                ],
            },
        }
        with _Receiver(envelope) as receiver:
            provider = lambda: factory  # noqa: E731 - typed provider
            protocol = MessageDeliveryService(
                provider, _policy()
            )
            client = GatewayDeliveryClient(receiver.url, timeout_sec=5.0)
            pump = MessageDeliveryPump(
                provider,
                protocol,
                GatewayMessageDeliverySender(client),
                DeliveryPumpPolicy.from_settings(SharedSettings()),
            )
            try:
                await pump.run_once()
                await pump.drain()
                await pump.run_once()
                await pump.drain()
            finally:
                await pump.close()
                await client.aclose()

        assert len(receiver.requests) == 1, "partial failure must not replay the whole message"
        row, attempts = await _state(factory, delivery_id)
        assert row.status == MESSAGE_FAILED
        assert len(attempts) == 1
        assert attempts[0].result_json["parts"][1]["status"] == "CANCELLED"
    finally:
        await runtime_db.dispose_engine()


def _policy():
    from muad_agent_runtime.application.delivery_lease import delivery_policy_from_settings

    return delivery_policy_from_settings(None)


async def test_same_target_key_keeps_one_intent(tenant: TenantContext) -> None:
    await runtime_db.dispose_engine()
    try:
        factory = runtime_db.get_session_factory()
        owner = uuid.uuid4()
        key = f"execution:{owner}:final"
        async with factory() as session, session.begin():
            first = await enqueue_message_delivery(
                session,
                tenant_id=tenant.tenant_id,
                owner_type="TASK",
                owner_id=owner,
                message_key=key,
                kind="TASK_RESULT",
                route=_route(),
                payload=MessageDeliveryPayload(text="正文"),
            )
            second = await enqueue_message_delivery(
                session,
                tenant_id=tenant.tenant_id,
                owner_type="TASK",
                owner_id=owner,
                message_key=key,
                kind="TASK_RESULT",
                route=_route(),
                payload=MessageDeliveryPayload(text="正文"),
            )
        assert first.id == second.id and second.created is False
        assert first.target_key == delivery_target_key(_route())
    finally:
        await runtime_db.dispose_engine()
