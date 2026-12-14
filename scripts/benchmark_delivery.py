#!/usr/bin/env python3
"""Delivery baseline/candidate harness (design §3.5).

The harness freezes the *current* delivery path before product changes and can later run the
same scenarios on a candidate build. It uses real PostgreSQL, a real Redis ping, real HTTP
(listener on loopback) and the real Worker/Runtime delivery loops. Tests call the same code
through `run_small_benchmark`; the CLI runs the full configured matrix.

Commands (design §3.5):

    uv run python scripts/benchmark_delivery.py baseline \
        --config "$DELIVERY_BENCH_CONFIG" --output "$DELIVERY_BENCH_DIR"
    uv run python scripts/benchmark_delivery.py candidate \
        --config "$DELIVERY_BENCH_CONFIG" --output "$DELIVERY_BENCH_DIR"
    uv run python scripts/benchmark_delivery.py compare --output "$DELIVERY_BENCH_DIR"

Config (JSON; put credentials outside the repo):

    {
      "tenant_id": "bench-tenant",
      "database_url": "postgresql+asyncpg://...",
      "redis_url": "redis://localhost:6379/10",
      "route": {"channel": "WECOM", "bot_id": "bench-bot", "external_user_id": "bench-user"},
      "scenarios": ["text_success", "outbox_success", "runtime_pump"],
      "repeats": 1,
      "thresholds": {"min_samples": 3, "p95_regression_pct": 10}
    }

The receiver is built in: it is a real HTTP listener that counts every delivery request. The
harness never treats an enqueue as delivery: expected rows must reach their terminal status.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import platform
import resource
import statistics
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:  # allow `python scripts/benchmark_delivery.py`
    sys.path.insert(0, str(REPO_ROOT))

from muad_agent_runtime.application.message_delivery import (  # noqa: E402
    MessageDeliveryPayload,
    TenantMessageDelivery,
)
from muad_agent_runtime.application.message_delivery_pump import (  # noqa: E402
    DeliveryPumpPolicy,
    GatewayMessageDeliverySender,
    MessageDeliveryPump,
)
from muad_agent_runtime.application.ports import (  # noqa: E402
    NullPlatformSettingsClient as RuntimeNullSettings,
)
from muad_agent_runtime.infrastructure.gateway_delivery_client import (  # noqa: E402
    GatewayDeliveryClient,
)
from muad_agent_runtime.infrastructure.models.runtime import MessageDelivery  # noqa: E402
from muad_agent_worker.application.delivery_routes import upsert_delivery_route  # noqa: E402
from muad_agent_worker.application.ports import (  # noqa: E402
    NullPlatformSettingsClient as WorkerNullSettings,
)
from muad_agent_worker.application.task_events import EntityType  # noqa: E402
from muad_agent_worker.delivery.client import (  # noqa: E402
    HttpWebchatInboxClient,
)
from muad_agent_worker.delivery.message_outbox import TaskMessageOutboxLoop  # noqa: E402
from muad_agent_worker.delivery.message_outbox_client import HttpMessageOutboxClient  # noqa: E402
from muad_agent_worker.delivery.records import DeliveryKind, DeliveryState  # noqa: E402
from muad_agent_worker.delivery.service import DeliveryLoop  # noqa: E402
from muad_agent_worker.infrastructure.models.runtime_operations import (  # noqa: E402
    RuntimeResultOutbox,
)
from muad_agent_worker.infrastructure.models.task import (  # noqa: E402
    TaskDelivery,
    TaskEvent,
    TaskExecution,
    TaskHumanInteraction,
    TaskMessageOutbox,
)
from muad_common import SharedSettings  # noqa: E402
from muad_common.db_counters import (  # noqa: E402
    install_db_counters,
    reset_db_counters,
    snapshot_db_counters,
)
from muad_contracts import (  # noqa: E402
    ControlOutboxStatus,
    DeliveryRouteInput,
    delivery_target_key,
)
from muad_message_delivery import execution_final_key  # noqa: E402

SCHEMA_VERSION = 1
DEFAULT_STRATEGY = "worker_runtime_inprocess"
DELIVERY_PATH = "/internal/deliveries"
OUTBOX_PATH = "/internal/message-deliveries"
WEBCHAT_PATH = "/internal/webchat/task-results"

DEFAULT_THRESHOLDS: dict[str, float | int] = {
    "min_samples": 3,
    "p95_regression_pct": 10.0,
    "p99_regression_pct": 15.0,
    "throughput_drop_pct": 10.0,
    "max_variation": 0.25,
}

SUPPORTED_SCENARIOS = frozenset(
    {
        "outbox_success",
        "outbox_retry",
        "runtime_pump",
        "webchat_inbox",
    }
)


class BenchmarkError(RuntimeError):
    """Config/environment defect: fail explicitly, never fabricate a sample."""


@dataclass(slots=True)
class ReceiverBehavior:
    """Programmable real-HTTP receiver behavior for one sample."""

    delivery_http_status: int = 200
    delivery_delivered: bool = True
    delivery_delay_ms: float = 0.0
    outbox_http_status: int = 200
    inbox_http_status: int = 200
    inbox_persisted: bool = True


@dataclass(frozen=True, slots=True)
class ReceiverRequest:
    path: str
    body: Mapping[str, Any]
    at: float


class BenchmarkReceiver:
    """Real loopback HTTP receiver with per-path counts and programmable failures."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: list[ReceiverRequest] = []
        self.behavior = ReceiverBehavior()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url: str | None = None

    @property
    def requests(self) -> tuple[ReceiverRequest, ...]:
        with self._lock:
            return tuple(self._requests)

    def reset(self) -> None:
        with self._lock:
            self._requests.clear()
        self.behavior = ReceiverBehavior()

    def start(self) -> str:
        if self._server is not None:
            raise BenchmarkError("receiver already started")
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:  # keep pytest output clean
                return

            def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    body = {}
                path = urlsplit(self.path).path
                owner._record(path, body if isinstance(body, dict) else {})
                owner._respond(self, path, body if isinstance(body, dict) else {})

            def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
                if urlsplit(self.path).path == "/__bench__/state":
                    owner._respond(self, "/__bench__/state", {})
                    return
                self.send_error(404)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        server.owner = owner  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, name="delivery-bench-receiver", daemon=True)
        thread.start()
        self._server, self._thread = server, thread
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        return self.url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None
        self.url = None

    def _record(self, path: str, body: Mapping[str, Any]) -> None:
        with self._lock:
            self._requests.append(ReceiverRequest(path=path, body=body, at=time.monotonic()))

    def count(self, path: str) -> int:
        return sum(1 for request in self.requests if request.path == path)

    def count_for_delivery_key(self, path: str, delivery_key: str) -> int:
        return sum(
            1
            for request in self.requests
            if request.path == path and str(request.body.get("delivery_key") or "") == delivery_key
        )

    def _respond(self, handler: BaseHTTPRequestHandler, path: str, body: Mapping[str, Any]) -> None:
        behavior = self.behavior
        if path == "/__bench__/state":
            payload = {
                "ok": True,
                "counts": dict(Counter(request.path for request in self.requests)),
                "requests": len(self.requests),
            }
            self._send(handler, 200, payload)
            return
        if path == DELIVERY_PATH:
            if behavior.delivery_delay_ms > 0:
                time.sleep(behavior.delivery_delay_ms / 1000.0)
            if behavior.delivery_http_status != 200:
                self._send(
                    handler,
                    behavior.delivery_http_status,
                    {"code": "COMMON_INTERNAL_ERROR", "data": None},
                )
                return
            self._send(
                handler,
                200,
                {
                    "code": "0",
                    "data": {
                        "accepted": True,
                        "delivered": behavior.delivery_delivered,
                        "duplicate": False,
                        "deduplicated": False,
                    },
                },
            )
            return
        if path == OUTBOX_PATH:
            if behavior.outbox_http_status != 200:
                self._send(
                    handler,
                    behavior.outbox_http_status,
                    {"code": "COMMON_INTERNAL_ERROR", "data": None},
                )
                return
            items = body.get("items") if isinstance(body, dict) else None
            results = []
            for item in items or []:
                results.append(
                    {
                        "owner_id": item.get("owner_id"),
                        "message_key": item.get("message_key"),
                        "target_key": item.get("target_key"),
                        "outcome": "ACCEPTED",
                        "receipt": {
                            "delivery_id": str(uuid.uuid4()),
                            "status": "PENDING",
                            "message_key": item.get("message_key"),
                            "target_key": item.get("target_key"),
                            "duplicate": False,
                        },
                    }
                )
            self._send(handler, 200, {"code": "0", "data": {"items": results}})
            return
        if path == WEBCHAT_PATH:
            if behavior.inbox_http_status != 200:
                self._send(
                    handler,
                    behavior.inbox_http_status,
                    {"code": "COMMON_INTERNAL_ERROR", "data": None},
                )
                return
            self._send(
                handler,
                200,
                {
                    "code": "0",
                    "data": {
                        "task_id": str(body.get("task_id") or ""),
                        "notification_id": str(uuid.uuid4()),
                        "seq": 1,
                        "persisted": behavior.inbox_persisted,
                        "duplicate": False,
                    },
                },
            )
            return
        self._send(handler, 404, {"code": "COMMON_NOT_FOUND", "data": None})

    @staticmethod
    def _send(handler: BaseHTTPRequestHandler, status: int, payload: Mapping[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(encoded)))
        handler.end_headers()
        handler.wfile.write(encoded)


@dataclass(frozen=True, slots=True)
class SeedResult:
    table: str
    row_ids: tuple[uuid.UUID, ...]
    expected_status: str
    expected_path: str
    expected_requests: int
    created_at: datetime
    webchat: bool = False
    extra_tenant_id: str | None = None


@dataclass(frozen=True, slots=True)
class ScenarioContext:
    session_factory: async_sessionmaker[AsyncSession]
    tenant_id: str
    settings: SharedSettings
    route: DeliveryRouteInput
    receiver: BenchmarkReceiver


async def _seed_task(
    session: AsyncSession,
    *,
    tenant_id: str,
    status: str,
    source_run_id: uuid.UUID | None = None,
    error_code: str | None = None,
    result: Mapping[str, Any] | None = None,
) -> TaskExecution:
    now = datetime.now(UTC)
    task = TaskExecution(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        parent_id=None,
        root_id=None,
        item_key=None,
        schedule_id=None,
        schedule_fire_id=None,
        schedule_revision_id=None,
        scheduled_at=None,
        source_run_id=source_run_id,
        source_operation_id=uuid.uuid4() if source_run_id is not None else None,
        source_tool_call_id="bench" if source_run_id is not None else None,
        completion_mode=None,
        agent_id=uuid.uuid4(),
        actor_user_id=uuid.uuid4(),
        task_type="SKILL",
        skill_id=None,
        skill_artifact_id=None,
        trigger_type="IMMEDIATE",
        skill_execution_mode="ASYNC",
        status=status,
        input_json={"reminder_text": "delivery benchmark"},
        result_json=dict(result or {"summary": "benchmark result", "result_status": "done"}),
        result_artifact_id=None,
        error_code=error_code,
        error_message=f"{error_code} benchmark" if error_code else None,
        failure_class=None,
        cancel_requested=False,
        deadline_at=now + timedelta(hours=1),
        execution_snapshot_schema_version=4,
        execution_snapshot_json={"schema_version": 4, "budget": {"execution_timeout_sec": 3600}},
        snapshot_hash="sha256:" + "0" * 64,
        idempotency_key=f"bench-{uuid.uuid4()}",
        priority=100,
        attempt=0,
        max_attempts=1,
        not_before=now,
        started_at=now,
        finished_at=now,
        create_time=now,
        update_time=now,
    )
    session.add(task)
    await session.flush()
    return task


async def _seed_route(
    session: AsyncSession, *, tenant_id: str, platform_user_id: uuid.UUID, route: DeliveryRouteInput
) -> uuid.UUID:
    return await upsert_delivery_route(
        session, tenant_id=tenant_id, platform_user_id=platform_user_id, route=route
    )


async def _seed_delivery(
    session: AsyncSession,
    *,
    task: TaskExecution,
    route_id: uuid.UUID,
    kind: str,
    delivery_key: str,
) -> TaskDelivery:
    now = datetime.now(UTC)
    row = TaskDelivery(
        id=uuid.uuid4(),
        tenant_id=task.tenant_id,
        execution_id=task.id,
        delivery_route_id=route_id,
        delivery_kind=kind,
        delivery_key=delivery_key,
        status=str(DeliveryState.PENDING),
        attempt_count=0,
        create_time=now,
        update_time=now,
    )
    session.add(row)
    await session.flush()
    return row


async def _seed_text(
    ctx: ScenarioContext, *, task_status: str = "COMPLETED", error_code: str | None = None
) -> SeedResult:
    async with ctx.session_factory() as session, session.begin():
        task = await _seed_task(
            session, tenant_id=ctx.tenant_id, status=task_status, error_code=error_code
        )
        route_id = await _seed_route(
            session, tenant_id=ctx.tenant_id, platform_user_id=task.actor_user_id, route=ctx.route
        )
        row = await _seed_delivery(
            session,
            task=task,
            route_id=route_id,
            kind=str(DeliveryKind.PUSH),
            delivery_key=execution_final_key(task.id),
        )
    return SeedResult(
        table="task_delivery",
        row_ids=(row.id,),
        expected_status=str(DeliveryState.SENT),
        expected_path=DELIVERY_PATH,
        expected_requests=1,
        created_at=row.create_time,
    )


async def _seed_question(ctx: ScenarioContext) -> SeedResult:
    async with ctx.session_factory() as session, session.begin():
        task = await _seed_task(session, tenant_id=ctx.tenant_id, status="WAITING_EXTERNAL")
        route_id = await _seed_route(
            session, tenant_id=ctx.tenant_id, platform_user_id=task.actor_user_id, route=ctx.route
        )
        interaction = TaskHumanInteraction(
            id=uuid.uuid4(),
            tenant_id=ctx.tenant_id,
            execution_id=task.id,
            owner_user_id=task.actor_user_id,
            agent_id=task.agent_id,
            interaction_type="INPUT",
            status="OPEN",
            question="benchmark question",
            input_schema=None,
            response_json=None,
            delivery_route_id=route_id,
            source_message_id=None,
            deadline_at=datetime.now(UTC) + timedelta(hours=1),
            create_time=datetime.now(UTC),
            update_time=datetime.now(UTC),
        )
        session.add(interaction)
        await session.flush()
        row = await _seed_delivery(
            session,
            task=task,
            route_id=route_id,
            kind=str(DeliveryKind.HUMAN_QUESTION),
            delivery_key=f"human:{interaction.id}",
        )
    return SeedResult(
        table="task_delivery",
        row_ids=(row.id,),
        expected_status=str(DeliveryState.SENT),
        expected_path=DELIVERY_PATH,
        expected_requests=1,
        created_at=row.create_time,
    )


async def _seed_outbox(ctx: ScenarioContext) -> SeedResult:
    async with ctx.session_factory() as session, session.begin():
        task = await _seed_task(session, tenant_id=ctx.tenant_id, status="COMPLETED")
        now = datetime.now(UTC)
        row = TaskMessageOutbox(
            id=uuid.uuid4(),
            tenant_id=ctx.tenant_id,
            task_id=task.id,
            message_key=execution_final_key(task.id),
            kind="TASK_RESULT",
            target_key=delivery_target_key(ctx.route),
            route_json=ctx.route.model_dump(mode="json"),
            payload_json={"text": "benchmark result", "attachments": []},
            status="PENDING",
            attempts=0,
            next_attempt_at=now - timedelta(seconds=1),
            lease_owner=None,
            lease_until=None,
            last_error_code=None,
            create_time=now,
            update_time=now,
        )
        session.add(row)
        await session.flush()
    return SeedResult(
        table="message_outbox",
        row_ids=(row.id,),
        expected_status="APPLIED",
        expected_path=OUTBOX_PATH,
        expected_requests=1,
        created_at=row.create_time,
    )


async def _seed_runtime_pump(ctx: ScenarioContext) -> SeedResult:
    async with ctx.session_factory() as session, session.begin():
        task = await _seed_task(session, tenant_id=ctx.tenant_id, status="COMPLETED")
        now = datetime.now(UTC)
        payload = MessageDeliveryPayload(text="benchmark result")
        row = MessageDelivery(
            id=uuid.uuid4(),
            tenant_id=ctx.tenant_id,
            owner_type="TASK",
            owner_id=task.id,
            message_key=execution_final_key(task.id),
            kind="TASK_RESULT",
            target_key=delivery_target_key(ctx.route),
            route_json=ctx.route.model_dump(mode="json"),
            payload_json=payload.to_json(),
            message_id=None,
            agent_id=task.agent_id,
            platform_user_id=task.actor_user_id,
            status="PENDING",
            attempt_count=0,
            next_attempt_at=now - timedelta(seconds=1),
            lease_owner=None,
            lease_epoch=0,
            lease_until=None,
            last_error_code=None,
            last_error_message=None,
            fallback_url=None,
            delivery_result=None,
            delivered_at=None,
            create_time=now,
            update_time=now,
        )
        session.add(row)
        await session.flush()
    return SeedResult(
        table="message_delivery",
        row_ids=(row.id,),
        expected_status="DELIVERED",
        expected_path=DELIVERY_PATH,
        expected_requests=1,
        created_at=row.create_time,
    )


async def _seed_webchat(ctx: ScenarioContext) -> SeedResult:
    async with ctx.session_factory() as session, session.begin():
        task = await _seed_task(
            session,
            tenant_id=ctx.tenant_id,
            status="COMPLETED",
            source_run_id=uuid.uuid4(),
        )
        now = datetime.now(UTC)
        route = DeliveryRouteInput(
            channel="WEBCHAT",
            bot_id="bench-webchat",
            external_user_id=str(task.actor_user_id),
        )
        route_id = await _seed_route(
            session, tenant_id=ctx.tenant_id, platform_user_id=task.actor_user_id, route=route
        )
        event = TaskEvent(
            id=uuid.uuid4(),
            tenant_id=ctx.tenant_id,
            entity_type=str(EntityType.EXECUTION),
            entity_id=task.id,
            seq=1,
            event_type="COMPLETED",
            payload_json={},
            occurred_at=now,
            create_time=now,
            update_time=now,
        )
        session.add(event)
        await session.flush()
        session.add(
            RuntimeResultOutbox(
                id=uuid.uuid4(),
                tenant_id=ctx.tenant_id,
                event_id=uuid.uuid4(),
                task_id=task.id,
                task_event_id=event.id,
                operation_id=uuid.uuid4(),
                task_snapshot_hash="sha256:" + "0" * 64,
                payload_json={},
                payload_hash="sha256:" + "0" * 64,
                status=ControlOutboxStatus.SENT,
                attempts=1,
                not_before=now,
                lease_owner=None,
                lease_until=None,
                last_error_code=None,
                create_time=now,
                update_time=now,
            )
        )
        row = await _seed_delivery(
            session,
            task=task,
            route_id=route_id,
            kind=str(DeliveryKind.PUSH),
            delivery_key=execution_final_key(task.id),
        )
    return SeedResult(
        table="task_delivery",
        row_ids=(row.id,),
        expected_status=str(DeliveryState.SENT),
        expected_path=WEBCHAT_PATH,
        expected_requests=1,
        created_at=row.create_time,
        webchat=True,
    )


async def _seed_many(ctx: ScenarioContext, count: int) -> SeedResult:
    rows: list[uuid.UUID] = []
    created_at = datetime.now(UTC)
    for index in range(count):
        tenant_id = ctx.tenant_id if index == 0 else f"{ctx.tenant_id}-other"
        async with ctx.session_factory() as session, session.begin():
            task = await _seed_task(session, tenant_id=tenant_id, status="COMPLETED")
            route_id = await _seed_route(
                session, tenant_id=tenant_id, platform_user_id=task.actor_user_id, route=ctx.route
            )
            row = await _seed_delivery(
                session,
                task=task,
                route_id=route_id,
                kind=str(DeliveryKind.PUSH),
                delivery_key=execution_final_key(task.id),
            )
            rows.append(row.id)
    return SeedResult(
        table="task_delivery",
        row_ids=tuple(rows),
        expected_status=str(DeliveryState.SENT),
        expected_path=DELIVERY_PATH,
        expected_requests=count,
        created_at=created_at,
        extra_tenant_id=f"{ctx.tenant_id}-other" if count > 1 else None,
    )


async def _seed_for(scenario: str, ctx: ScenarioContext) -> SeedResult:
    if scenario == "text_retry":
        return replace(await _seed_text(ctx), expected_requests=2)
    if scenario in {"text_success", "idle_first", "slow_target"}:
        return await _seed_text(ctx)
    if scenario == "failure_notice":
        return await _seed_text(ctx, task_status="FAILED", error_code="TASK_FAILED")
    if scenario == "cancel_notice":
        return await _seed_text(ctx, task_status="CANCELLED")
    if scenario == "question_open":
        return await _seed_question(ctx)
    if scenario == "outbox_retry":
        return replace(await _seed_outbox(ctx), expected_requests=2)
    if scenario == "outbox_success":
        return await _seed_outbox(ctx)
    if scenario == "runtime_pump":
        return await _seed_runtime_pump(ctx)
    if scenario == "webchat_inbox":
        return await _seed_webchat(ctx)
    if scenario == "burst":
        return await _seed_many(ctx, 3)
    if scenario == "cross_tenant":
        return await _seed_many(ctx, 2)
    raise BenchmarkError(f"unknown scenario {scenario!r}")


async def _status_of(
    session_factory: async_sessionmaker[AsyncSession], table: str, row_ids: Sequence[uuid.UUID]
) -> str:
    async with session_factory() as session:
        if table == "task_delivery":
            values = list(
                await session.scalars(sa.select(TaskDelivery.status).where(TaskDelivery.id.in_(row_ids)))
            )
        elif table == "message_outbox":
            values = list(
                await session.scalars(
                    sa.select(TaskMessageOutbox.status).where(TaskMessageOutbox.id.in_(row_ids))
                )
            )
        elif table == "message_delivery":
            values = list(
                await session.scalars(
                    sa.select(MessageDelivery.status).where(MessageDelivery.id.in_(row_ids))
                )
            )
        else:
            raise BenchmarkError(f"unknown table {table!r}")
    if not values:
        return "MISSING"
    return values[0] if len(set(values)) == 1 else "MIXED"


def _delivery_loop(
    ctx: ScenarioContext, client: httpx.AsyncClient, *, webchat: bool = False
) -> DeliveryLoop:
    return DeliveryLoop(
        ctx.session_factory,
        ctx.settings,
        settings_client=WorkerNullSettings(),
        webchat_inbox=HttpWebchatInboxClient(ctx.receiver.url or "", client) if webchat else None,
    )


def _outbox_loop(ctx: ScenarioContext, client: httpx.AsyncClient) -> TaskMessageOutboxLoop:
    return TaskMessageOutboxLoop(
        ctx.session_factory,
        HttpMessageOutboxClient(ctx.receiver.url or "", client),
        ctx.settings,
        settings_client=WorkerNullSettings(),
        lease_owner=f"bench-outbox-{uuid.uuid4().hex[:8]}",
    )


async def _run_delivery_once(
    ctx: ScenarioContext, *, webchat: bool, now: datetime | None = None
) -> None:
    async with httpx.AsyncClient(base_url=ctx.receiver.url or "", timeout=15.0, trust_env=False) as client:
        await _delivery_loop(ctx, client, webchat=webchat).run_once(now=now)


async def _run_delivery_batch(ctx: ScenarioContext, count: int) -> None:
    async with httpx.AsyncClient(base_url=ctx.receiver.url or "", timeout=15.0, trust_env=False) as client:
        loop = _delivery_loop(ctx, client)
        for _ in range(count + 2):
            if await loop.run_once() is None:
                break


async def _run_outbox_once(
    ctx: ScenarioContext, *, now: datetime | None = None
) -> None:
    async with httpx.AsyncClient(base_url=ctx.receiver.url or "", timeout=15.0, trust_env=False) as client:
        await _outbox_loop(ctx, client).run_once(now=now)


async def _run_outbox_batch(ctx: ScenarioContext, count: int) -> None:
    async with httpx.AsyncClient(base_url=ctx.receiver.url or "", timeout=15.0, trust_env=False) as client:
        loop = _outbox_loop(ctx, client)
        for _ in range(count + 2):
            if await loop.run_once() is None:
                break


async def _run_pump(ctx: ScenarioContext) -> None:
    settings = ctx.settings
    provider = lambda: ctx.session_factory  # noqa: E731 - tiny typed provider
    client = GatewayDeliveryClient(ctx.receiver.url or "", timeout_sec=5.0)
    pump = MessageDeliveryPump(
        provider,
        TenantMessageDelivery(provider, RuntimeNullSettings()),
        GatewayMessageDeliverySender(client),
        DeliveryPumpPolicy.from_settings(settings),
    )
    try:
        await pump.run_once()
        await pump.drain()
    finally:
        await pump.close()
        await client.aclose()


async def _execute_scenario(scenario: str, ctx: ScenarioContext, seed: SeedResult) -> None:
    if scenario in {"text_success", "idle_first", "failure_notice", "cancel_notice"}:
        await _run_delivery_once(ctx, webchat=False)
        return
    if scenario == "slow_target":
        ctx.receiver.behavior.delivery_delay_ms = 50.0
        await _run_delivery_once(ctx, webchat=False)
        return
    if scenario == "text_retry":
        ctx.receiver.behavior.delivery_http_status = 500
        await _run_delivery_once(ctx, webchat=False)
        ctx.receiver.behavior = ReceiverBehavior()
        await _run_delivery_once(
            ctx, webchat=False, now=datetime.now(UTC) + timedelta(seconds=11)
        )
        return
    if scenario == "question_open":
        await _run_delivery_once(ctx, webchat=False)
        return
    if scenario == "webchat_inbox":
        await _run_delivery_once(ctx, webchat=True)
        return
    if scenario == "outbox_success":
        await _run_outbox_once(ctx)
        return
    if scenario == "outbox_retry":
        ctx.receiver.behavior.outbox_http_status = 500
        await _run_outbox_once(ctx)
        ctx.receiver.behavior = ReceiverBehavior()
        await _run_outbox_once(ctx, now=datetime.now(UTC) + timedelta(seconds=31))
        return
    if scenario == "runtime_pump":
        await _run_pump(ctx)
        return
    if scenario in {"burst", "cross_tenant"}:
        if seed.table == "task_delivery":
            await _run_delivery_batch(ctx, seed.expected_requests)
            return
    raise BenchmarkError(f"scenario {scenario!r} has no runner")


def _percentile(values: Sequence[float], quantile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * quantile))))
    return float(ordered[index])


def _db_counts() -> tuple[int, int]:
    statements = transactions = 0
    for (_service, _stage, kind), value in snapshot_db_counters().items():
        if kind == "statement":
            statements += value
        elif kind == "transaction":
            transactions += value
    return statements, transactions


def _cpu_times() -> tuple[float, int]:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return (usage.ru_utime + usage.ru_stime) * 1000.0, int(usage.ru_maxrss)


async def _sample_scenario(
    scenario: str, *, ctx: ScenarioContext, iteration: int
) -> dict[str, Any]:
    ctx.receiver.reset()
    seed = await _seed_for(scenario, ctx)
    reset_db_counters()
    started = time.perf_counter()
    created = datetime.now(UTC)
    before_cpu, before_rss = _cpu_times()
    try:
        await _execute_scenario(scenario, ctx, seed)
    except Exception as exc:  # noqa: BLE001 - a benchmark sample must record the failure
        failure = f"{type(exc).__name__}: {exc}"
    else:
        failure = ""
    latency_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
    after_cpu, after_rss = _cpu_times()
    statements, transactions = _db_counts()
    status = await _status_of(ctx.session_factory, seed.table, seed.row_ids)
    requests = ctx.receiver.count(seed.expected_path)
    planned = seed.expected_requests
    duplicates = max(0, requests - planned)
    missing = max(0, planned - requests)
    unknown = 1 if status == "UNKNOWN" else 0
    metrics_complete = bool(
        not failure
        and status == seed.expected_status
        and statements > 0
        and requests > 0
    )
    return {
        "iteration": iteration,
        "latency_ms": round(latency_ms, 3),
        "queue_wait_ms": round(max(0.0, (created - seed.created_at).total_seconds() * 1000.0), 3),
        "sql_statements": statements,
        "sql_transactions": transactions,
        "http_requests": requests,
        "planned": planned,
        "received": requests,
        "duplicates": duplicates,
        "missing": missing,
        "unknown": unknown,
        "terminal_status": status,
        "metrics_complete": metrics_complete,
        "cpu_ms": round(max(0.0, after_cpu - before_cpu), 3),
        "max_rss_kb": after_rss,
        "failure": failure,
    }


def _scenario_report(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    latencies = [float(sample["latency_ms"]) for sample in samples]
    planned = sum(int(sample["planned"]) for sample in samples)
    received = sum(int(sample["received"]) for sample in samples)
    duplicates = sum(int(sample["duplicates"]) for sample in samples)
    missing = sum(int(sample["missing"]) for sample in samples)
    unknown = sum(int(sample["unknown"]) for sample in samples)
    total_seconds = sum(latencies) / 1000.0
    return {
        "samples": list(samples),
        "correctness": {
            "planned": planned,
            "received": received,
            "duplicates": duplicates,
            "missing": missing,
            "unknown": unknown,
        },
        "summary": {
            "count": len(samples),
            "p50_ms": round(_percentile(latencies, 0.50), 3),
            "p95_ms": round(_percentile(latencies, 0.95), 3),
            "p99_ms": round(_percentile(latencies, 0.99), 3),
            "throughput_per_sec": round(planned / total_seconds, 3) if total_seconds > 0 else 0.0,
            "sql_statements_avg": round(
                sum(int(sample["sql_statements"]) for sample in samples) / max(1, len(samples)), 3
            ),
            "http_requests_avg": round(
                sum(int(sample["http_requests"]) for sample in samples) / max(1, len(samples)), 3
            ),
            "metrics_complete": all(bool(sample["metrics_complete"]) for sample in samples),
        },
    }


async def run_small_benchmark(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    settings: SharedSettings,
    scenarios: Sequence[str],
    repeats: int = 1,
    label: str = "baseline",
    thresholds: Mapping[str, Any] | None = None,
    route: DeliveryRouteInput | None = None,
) -> dict[str, Any]:
    """Run the real in-process delivery paths against a real loopback HTTP receiver."""
    receiver = BenchmarkReceiver()
    receiver.start()
    ctx = ScenarioContext(
        session_factory=session_factory,
        tenant_id=tenant_id,
        settings=settings,
        route=route or DeliveryRouteInput(channel="WECOM", bot_id="bench-bot", external_user_id="bench-user"),
        receiver=receiver,
    )
    try:
        result: dict[str, Any] = {}
        for scenario in scenarios:
            if scenario not in SUPPORTED_SCENARIOS:
                raise BenchmarkError(f"unknown scenario {scenario!r}")
            # 一次不计样板的预热：消除首样本的进程/连接池冷启动，不改测量口径。
            await _sample_scenario(scenario, ctx=ctx, iteration=-1)
            samples = [
                await _sample_scenario(scenario, ctx=ctx, iteration=index)
                for index in range(repeats)
            ]
            result[scenario] = _scenario_report(samples)
        report = {
            "schema": SCHEMA_VERSION,
            "label": label,
            "run_id": uuid.uuid4().hex,
            "generated_at": datetime.now(UTC).isoformat(),
            "thresholds": dict(thresholds or DEFAULT_THRESHOLDS),
            "config_fingerprint": _config_fingerprint(
                tenant_id=tenant_id,
                route=ctx.route,
                scenarios=scenarios,
                repeats=repeats,
                thresholds=thresholds or DEFAULT_THRESHOLDS,
            ),
            "build": _build_summary(),
            "scenarios": result,
            "known_gaps": [
                "partial success / unknown are covered by the full stack matrix (TASK-015), "
                "not by this in-process small sample",
            ],
        }
        return report
    finally:
        receiver.stop()


async def run_benchmark(
    *,
    mode: str,
    config: Mapping[str, Any],
    output_dir: Path,
) -> dict[str, Any]:
    database_url = str(config.get("database_url") or SharedSettings().database_url or "")
    redis_url = str(config.get("redis_url") or SharedSettings().redis_url or "")
    if not database_url.startswith(("postgresql+asyncpg://", "postgresql://")):
        raise BenchmarkError("database_url must be a PostgreSQL async URL")
    if not redis_url.startswith(("redis://", "rediss://")):
        raise BenchmarkError("redis_url must be a redis(s) URL")
    await _check_redis(redis_url)
    engine = create_async_engine(database_url, pool_pre_ping=True)
    install_db_counters(engine, service="benchmark")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = str(config.get("tenant_id") or "").strip()
    if not tenant_id:
        raise BenchmarkError("tenant_id is required")
    route = DeliveryRouteInput.model_validate(config.get("route") or {})
    scenarios = tuple(str(item) for item in config.get("scenarios") or ())
    if not scenarios:
        raise BenchmarkError("scenarios must be a non-empty list")
    repeats = int(config.get("repeats") or 1)
    if repeats < 1:
        raise BenchmarkError("repeats must be >= 1")
    thresholds = _normalize_thresholds(config.get("thresholds"))
    try:
        report = await run_small_benchmark(
            session_factory=factory,
            tenant_id=tenant_id,
            settings=SharedSettings(),
            scenarios=scenarios,
            repeats=repeats,
            label=mode,
            thresholds=thresholds,
            route=route,
        )
        report["label"] = mode
        report["build"] = {**_build_summary(), "benchmark": "inprocess"}
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / f"{mode}.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return report
    finally:
        await _cleanup_tenant(factory, tenant_id)
        await _cleanup_tenant(factory, f"{tenant_id}-other")
        await engine.dispose()


async def _check_redis(url: str) -> None:
    try:
        import redis.asyncio as redis
    except ImportError as exc:  # pragma: no cover - dependency is in dev extras
        raise BenchmarkError("redis package is required for the baseline") from exc
    client = redis.from_url(url, decode_responses=True)
    try:
        await client.ping()
    except Exception as exc:  # noqa: BLE001 - real boundary failure must be explicit
        raise BenchmarkError(f"redis is not reachable: {type(exc).__name__}") from exc
    finally:
        await client.aclose()


async def _cleanup_tenant(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str
) -> None:
    """Remove benchmark rows; the caller uses an isolated database in tests."""
    async with session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "DELETE FROM task.task_delivery_attempt WHERE delivery_id IN "
                "(SELECT id FROM task.task_delivery WHERE tenant_id = :tenant)"
            ),
            {"tenant": tenant_id},
        )
        for statement in (
            "DELETE FROM task.task_delivery WHERE tenant_id = :tenant",
            "DELETE FROM task.message_outbox WHERE tenant_id = :tenant",
            "DELETE FROM task.task_human_interaction WHERE tenant_id = :tenant",
            "DELETE FROM task.runtime_result_outbox WHERE tenant_id = :tenant",
            "DELETE FROM task.task_event WHERE tenant_id = :tenant",
            "DELETE FROM task.task_execution WHERE tenant_id = :tenant",
            "DELETE FROM task.delivery_route WHERE tenant_id = :tenant",
            "DELETE FROM runtime.message_delivery_attempt WHERE tenant_id = :tenant",
            "DELETE FROM runtime.message_delivery WHERE tenant_id = :tenant",
        ):
            await session.execute(sa.text(statement), {"tenant": tenant_id})


def _normalize_thresholds(raw: object) -> dict[str, float | int]:
    values: dict[str, float | int] = dict(DEFAULT_THRESHOLDS)
    if raw is not None:
        if not isinstance(raw, Mapping):
            raise BenchmarkError("thresholds must be an object")
        for key, value in raw.items():
            if key not in values:
                raise BenchmarkError(f"unknown threshold {key!r}")
            values[key] = value  # type: ignore[assignment]
    if int(values["min_samples"]) < 1:
        raise BenchmarkError("thresholds.min_samples must be >= 1")
    return values


def _config_fingerprint(
    *,
    tenant_id: str,
    route: DeliveryRouteInput,
    scenarios: Sequence[str],
    repeats: int,
    thresholds: Mapping[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "tenant_id": tenant_id,
            "route": route.model_dump(mode="json"),
            "scenarios": list(scenarios),
            "repeats": repeats,
            "thresholds": dict(thresholds),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _git(*args: str) -> bytes:
    try:
        return subprocess.run(
            ["git", *args], cwd=REPO_ROOT, check=True, capture_output=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return b""


def _build_summary() -> dict[str, Any]:
    head = _git("rev-parse", "HEAD").decode("utf-8", "replace").strip()
    status = _git("status", "--porcelain").decode("utf-8", "replace")
    diff = _git("diff", "--binary", "HEAD")
    untracked = _git("ls-files", "-o", "--exclude-standard").decode("utf-8", "replace").splitlines()
    allowed = ("apps/", "packages/", "scripts/", "tests/", "migrations/", "config/")
    untracked_parts: list[bytes] = []
    for name in sorted(untracked):
        if name in {"pyproject.toml", "uv.lock", "requirements.txt"} or name.startswith(allowed):
            path = REPO_ROOT / name
            if path.is_file():
                untracked_parts.append(name.encode("utf-8") + b"\0" + path.read_bytes())
    lock = REPO_ROOT / "uv.lock"
    migrations = sorted((REPO_ROOT / "migrations" / "versions").glob("*.py"))
    fingerprint = hashlib.sha256()
    lock_bytes = lock.read_bytes() if lock.exists() else b""
    for part in (head.encode(), status.encode(), diff, *untracked_parts, lock_bytes):
        fingerprint.update(part)
        fingerprint.update(b"\0")
    return {
        "head": head or "unknown",
        "dirty": bool(status.strip()),
        "worktree_sha256": fingerprint.hexdigest(),
        "uv_lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest() if lock.exists() else "missing",
        "migration_head": migrations[-1].name if migrations else "missing",
        "python": platform.python_version(),
        "platform": platform.platform(),
    }


def compare_reports(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    thresholds: Mapping[str, Any] | None = None,
) -> list[str]:
    """Return human-readable failures; an empty list means the candidate is comparable."""
    limits = _normalize_thresholds(thresholds or candidate.get("thresholds") or baseline.get("thresholds"))
    min_samples = int(limits["min_samples"])
    failures: list[str] = []
    if baseline.get("schema") != SCHEMA_VERSION or candidate.get("schema") != SCHEMA_VERSION:
        failures.append("schema mismatch")
    if baseline.get("config_fingerprint") != candidate.get("config_fingerprint"):
        failures.append("config fingerprint mismatch")
    baseline_scenarios = baseline.get("scenarios") or {}
    candidate_scenarios = candidate.get("scenarios") or {}
    if not isinstance(baseline_scenarios, Mapping) or not isinstance(candidate_scenarios, Mapping):
        return failures + ["scenarios must be objects"]
    missing = sorted(set(baseline_scenarios) - set(candidate_scenarios))
    extra = sorted(set(candidate_scenarios) - set(baseline_scenarios))
    if missing:
        failures.append(f"missing candidate scenarios: {', '.join(missing)}")
    if extra:
        failures.append(f"unexpected candidate scenarios: {', '.join(extra)}")
    for name in sorted(set(baseline_scenarios) & set(candidate_scenarios)):
        before = baseline_scenarios[name]
        after = candidate_scenarios[name]
        before_samples = list(before.get("samples") or ())
        after_samples = list(after.get("samples") or ())
        if len(before_samples) < min_samples or len(after_samples) < min_samples:
            failures.append(
                f"{name}: insufficient samples "
                f"({len(before_samples)}/{len(after_samples)} < {min_samples})"
            )
            continue
        if len(before_samples) != len(after_samples):
            failures.append(f"{name}: sample count mismatch ({len(before_samples)} vs {len(after_samples)})")
        if not all(bool(sample.get("metrics_complete")) for sample in after_samples):
            failures.append(f"{name}: candidate metrics incomplete")
        correctness = after.get("correctness") or _correctness(after_samples)
        planned = int(correctness.get("planned") or 0)
        received = int(correctness.get("received") or 0)
        duplicates = int(correctness.get("duplicates") or 0)
        missing_count = int(correctness.get("missing") or 0)
        if planned < 1:
            failures.append(f"{name}: candidate planned zero deliveries")
        if received != planned or duplicates or missing_count:
            failures.append(
                f"{name}: correctness mismatch (planned={planned} received={received} "
                f"duplicates={duplicates} missing={missing_count})"
            )
        before_latency = [float(sample["latency_ms"]) for sample in before_samples]
        after_latency = [float(sample["latency_ms"]) for sample in after_samples]
        before_p95, after_p95 = _percentile(before_latency, 0.95), _percentile(after_latency, 0.95)
        before_p99, after_p99 = _percentile(before_latency, 0.99), _percentile(after_latency, 0.99)
        if before_p95 > 0 and after_p95 > before_p95 * (1 + float(limits["p95_regression_pct"]) / 100):
            failures.append(f"{name}: p95 regression {before_p95:.1f}ms -> {after_p95:.1f}ms")
        if before_p99 > 0 and after_p99 > before_p99 * (1 + float(limits["p99_regression_pct"]) / 100):
            failures.append(f"{name}: p99 regression {before_p99:.1f}ms -> {after_p99:.1f}ms")
        before_throughput = _throughput(before_samples)
        after_throughput = _throughput(after_samples)
        if before_throughput > 0 and after_throughput < before_throughput * (
            1 - float(limits["throughput_drop_pct"]) / 100
        ):
            failures.append(
                f"{name}: throughput drop {before_throughput:.2f}/s -> {after_throughput:.2f}/s"
            )
        mean = statistics.fmean(after_latency) if after_latency else 0.0
        variation = statistics.pstdev(after_latency) / mean if mean > 0 and len(after_latency) > 1 else 0.0
        if variation > float(limits["max_variation"]):
            failures.append(f"{name}: variation {variation:.3f} > {limits['max_variation']}")
    return failures


def _correctness(samples: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    return {
        "planned": sum(int(sample.get("planned") or 0) for sample in samples),
        "received": sum(int(sample.get("received") or 0) for sample in samples),
        "duplicates": sum(int(sample.get("duplicates") or 0) for sample in samples),
        "missing": sum(int(sample.get("missing") or 0) for sample in samples),
        "unknown": sum(int(sample.get("unknown") or 0) for sample in samples),
    }


def _throughput(samples: Sequence[Mapping[str, Any]]) -> float:
    total_seconds = sum(float(sample.get("latency_ms") or 0.0) for sample in samples) / 1000.0
    planned = sum(int(sample.get("planned") or 0) for sample in samples)
    return planned / total_seconds if total_seconds > 0 else 0.0


def load_config(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BenchmarkError(f"cannot read config {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise BenchmarkError(f"config is not valid JSON: {exc.msg}") from exc
    if not isinstance(raw, dict):
        raise BenchmarkError("config top-level must be an object")
    try:
        DeliveryRouteInput.model_validate(raw.get("route") or {})
    except ValueError as exc:
        raise BenchmarkError(f"route is invalid: {exc}") from exc
    scenarios = raw.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios:
        raise BenchmarkError("scenarios must be a non-empty list")
    for scenario in scenarios:
        if scenario not in SUPPORTED_SCENARIOS:
            raise BenchmarkError(f"unknown scenario {scenario!r}")
    _normalize_thresholds(raw.get("thresholds"))
    return raw


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="benchmark_delivery.py", description="delivery baseline/candidate harness"
    )
    parser.add_argument("mode", choices=("baseline", "candidate", "compare"))
    parser.add_argument("--config", default=None, help="JSON config (credentials outside the repo)")
    parser.add_argument("--output", required=True, help="evidence directory")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    output_dir = Path(args.output)
    if args.mode == "compare":
        try:
            baseline = json.loads((output_dir / "baseline.json").read_text(encoding="utf-8"))
            candidate = json.loads((output_dir / "candidate.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"compare: cannot load reports: {exc}", file=sys.stderr)
            return 1
        failures = compare_reports(baseline, candidate)
        if failures:
            for failure in failures:
                print(f"compare: FAIL {failure}", file=sys.stderr)
            return 1
        print("compare: ok")
        return 0
    if not args.config:
        print(f"{args.mode}: --config is required", file=sys.stderr)
        return 2
    try:
        config = load_config(Path(args.config))
        report = asyncio.run(run_benchmark(mode=args.mode, config=config, output_dir=output_dir))
    except BenchmarkError as exc:
        print(f"{args.mode}: {exc}", file=sys.stderr)
        return 2
    print(
        f"{args.mode}: wrote {output_dir / (args.mode + '.json')} "
        f"scenarios={len(report['scenarios'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
