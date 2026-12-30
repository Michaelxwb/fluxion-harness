from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator

import pytest
import sqlalchemy as sa
from fastapi import Request
from httpx import AsyncClient, Response
from muad_agent_worker.api import tasks
from muad_agent_worker.application.submissions import SubmissionEndpoint, TaskSubmissionService
from muad_agent_worker.application.task_service import TaskService
from muad_agent_worker.infrastructure.db import get_engine
from muad_agent_worker.infrastructure.models.runtime_operations import RuntimeOperation
from muad_agent_worker.infrastructure.models.task import DeliveryRoute, TaskDelivery, TaskEvent, TaskExecution
from muad_agent_worker.infrastructure.models.task_submission import UNIQUE_SUBMISSION_INDEX, TaskSubmission
from muad_agent_worker.infrastructure.wakeup_hint import RedisWakeupNotifier, Wakeup
from muad_agent_worker.main import app
from muad_agent_worker.worker.claimer import TaskClaimer
from muad_common.db_errors import is_unique_violation
from muad_contracts import (
    WAKEUP_CHANNEL_TASK,
    CompletionMode,
    CreateTaskRequest,
    DeliveryRouteInput,
    RuntimeOperationInput,
)
from muad_contracts.platform_settings import PlatformSettingsSnapshot
from muad_contracts.snapshot import snapshot_hash
from redis.asyncio import Redis
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_worker.conftest import RecordingNotifier, TenantContext
from agent_worker.helpers import (
    count_tasks,
    create_task_payload,
    internal_service_headers,
)
from tests.agent_runtime.http_server import serve_bound
from tests.sql_capture import capture_sql


def _headers(tenant: TenantContext) -> dict[str, str]:
    return internal_service_headers(tenant.tenant_id)


async def test_task_api_create_get_list_cancel(client: AsyncClient, tenant: TenantContext) -> None:
    payload = create_task_payload(tenant, idempotency_key="api-task").model_dump(mode="json")
    created = await client.post("/internal/tasks", json=payload, headers=_headers(tenant))
    assert created.status_code == 200
    data = created.json()["data"]
    assert data["status"] == "QUEUED"
    task_id = data["task_id"]

    detail = await client.get(f"/internal/tasks/{task_id}", headers=_headers(tenant))
    assert detail.status_code == 200
    body = detail.json()["data"]
    assert body["task_id"] == task_id
    assert body["status"] == "QUEUED"
    assert body["task_type"] == "SKILL"
    assert body["skill_execution_mode"] == "ASYNC"
    assert body["trigger_type"] == "IMMEDIATE"

    listing = await client.get(
        "/internal/tasks",
        params={"status": "QUEUED", "page": 1, "page_size": 20},
        headers=_headers(tenant),
    )
    assert listing.status_code == 200
    page = listing.json()["data"]
    assert page["total"] == 1
    assert page["items"][0]["task_id"] == task_id

    cancelled = await client.post(f"/internal/tasks/{task_id}/cancel", headers=_headers(tenant))
    assert cancelled.status_code == 200
    assert cancelled.json()["data"]["status"] == "CANCELLED"

    terminal = await client.post(f"/internal/tasks/{task_id}/cancel", headers=_headers(tenant))
    assert terminal.json()["data"]["status"] == "CANCELLED"


async def test_task_api_rejects_unknown_and_invalid(client: AsyncClient, tenant: TenantContext) -> None:
    missing = await client.get(f"/internal/tasks/{uuid.uuid4()}", headers=_headers(tenant))
    assert missing.status_code == 404
    assert missing.json()["code"] == "COMMON_NOT_FOUND"

    payload = create_task_payload(tenant, idempotency_key="api-invalid").model_dump(mode="json")
    payload["unexpected"] = True
    invalid = await client.post("/internal/tasks", json=payload, headers=_headers(tenant))
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "COMMON_VALIDATION_ERROR"


async def test_non_standard_json_payload_is_rejected_at_the_boundary(
    client: AsyncClient, tenant: TenantContext
) -> None:
    """非 JSON 的值（NaN）必须在**请求边界**被拒，而不是落到 jsonb 列才炸（2026-10-07）。

    Python 的 `json` 默认既接受也生成 `NaN`/`Infinity`（JSON 规范里没有这两个字面量），所以它
    能一路穿过 DTO 校验与幂等指纹，直到 `INSERT ... input_json::jsonb` 才被 PostgreSQL 拒掉
    （实测 `invalid input syntax for type json`，`Token "NaN" is invalid`）——用户拿到的是
    **500**，而这是调用方送错了载荷，该拿 422。

    同一条规则也管幂等键：默认序列化会把不同的 NaN 都写成 `"NaN"`，两份语义不同的载荷会命中
    同一个指纹（见 `muad_contracts.canonical`）。
    """
    payload = create_task_payload(tenant, idempotency_key="non-json-nan").model_dump(mode="json")
    payload["input"] = {"threshold": "NAN_PLACEHOLDER"}
    raw = json.dumps(payload, ensure_ascii=False).replace('"NAN_PLACEHOLDER"', "NaN")

    response = await client.post(
        "/internal/tasks",
        content=raw.encode("utf-8"),
        headers={**internal_service_headers(tenant.tenant_id), "Content-Type": "application/json"},
    )

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "COMMON_VALIDATION_ERROR"
    assert await count_tasks(tenant, idempotency_key="non-json-nan") == 0, "非法载荷不得落库"


@pytest.fixture
async def publishes(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[list[tuple[str, str]]]:
    """Count only this Worker's successful Redis publishes, even with shared Pub/Sub channels."""
    observed: list[tuple[str, str]] = []
    async with Redis.from_url(tenant.settings.require_redis_url(), decode_responses=True) as redis:
        await redis.ping()
        publish = redis.publish

        async def record(channel: str, message: str) -> int:
            subscribers = await publish(channel, message)
            observed.append((channel, message))
            return subscribers

        monkeypatch.setattr(redis, "publish", record)
        monkeypatch.setattr(app.state, "wakeup_notifier", RedisWakeupNotifier(redis), raising=False)
        yield observed


def _submission(tenant: TenantContext, *, operation: bool) -> CreateTaskRequest:
    run_id = uuid.uuid4()
    return create_task_payload(
        tenant, source_run_id=run_id,
        delivery_route=DeliveryRouteInput(channel="WEBCHAT", bot_id="bot", external_user_id="user"),
        runtime_operation=RuntimeOperationInput(
            source_run_id=run_id, operation_id=uuid.uuid4(), source_tool_call_id="call",
            completion_mode=CompletionMode.DETACH,
        ) if operation else None,
    )


async def _assert_admitted(tenant: TenantContext, request: CreateTaskRequest, first: Response) -> None:
    async with tenant.session_factory() as session:
        task = (await session.scalars(sa.select(TaskExecution).where(
            TaskExecution.tenant_id == tenant.tenant_id,
        ))).one()
        receipt = (await session.scalars(sa.select(TaskSubmission).where(
            TaskSubmission.tenant_id == tenant.tenant_id,
        ))).one()
        assert str(task.id) == first.json()["data"]["task_id"]
        assert receipt.task_id == task.id and receipt.response_json == first.json()["data"]
        queued = (await session.scalars(sa.select(TaskEvent.entity_id).where(
            TaskEvent.tenant_id == tenant.tenant_id, TaskEvent.event_type == "QUEUED",
        ))).all()
        assert queued == [task.id]
        deliveries = (await session.scalars(sa.select(TaskDelivery.execution_id).where(
            TaskDelivery.tenant_id == tenant.tenant_id,
        ))).all()
        assert deliveries == [task.id]
        operations = (await session.execute(
            sa.select(RuntimeOperation.operation_id, RuntimeOperation.task_id)
            .where(RuntimeOperation.tenant_id == tenant.tenant_id)
        )).all()
        source = request.runtime_operation
        assert operations == ([(source.operation_id, task.id)] if source else [])


async def _race_posts(
    client: AsyncClient, tenant: TenantContext, payload: CreateTaskRequest,
    monkeypatch: pytest.MonkeyPatch, *, claimed: bool, mismatch: bool,
) -> tuple[Response, Response, list[str], list[str]]:
    entered, resume = asyncio.Event(), asyncio.Event()
    backends: set[int] = set()
    create = TaskService.create

    async def pause_first(service: TaskService, body: CreateTaskRequest) -> TaskExecution:
        raw = await (await service._session.connection()).get_raw_connection()
        backends.add(raw.driver_connection.get_server_pid())
        if not entered.is_set():
            entered.set()
            await asyncio.wait_for(resume.wait(), 10)
        return await create(service, body)

    monkeypatch.setattr(TaskService, "create", pause_first)
    body = payload.model_dump(mode="json")
    other = {**body, "input": {"customers": ["B"]}} if mismatch else body
    with capture_sql(get_engine()) as before:
        delayed = asyncio.create_task(client.post("/internal/tasks", json=other))
        await asyncio.wait_for(entered.wait(), 10)
    try:
        with capture_sql(get_engine()) as initial:
            first = await client.post("/internal/tasks", json=body)
        assert first.status_code == 200, first.text
        if claimed:
            task = await TaskClaimer(tenant.session_factory, tenant.settings).claim_one("worker")
            assert task and task.status == "RUNNING" and str(task.id) == first.json()["data"]["task_id"]
    finally:
        with capture_sql(get_engine()) as after:
            resume.set()
            late = await delayed
    assert len(backends) == 2
    return first, late, initial, before + after


@pytest.mark.parametrize(("claimed", "operation", "mismatch"), [
    (False, False, False), (True, True, False), (True, False, True),
])
async def test_concurrent_task_post_replays_first_receipt_and_publishes_once(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch, publishes: list[tuple[str, str]],
    claimed: bool, operation: bool, mismatch: bool,
) -> None:
    payload = _submission(tenant, operation=operation)
    async with serve_bound(app) as url, AsyncClient(base_url=url, headers=_headers(tenant)) as client:
        first, late, initial, raced = await _race_posts(
            client, tenant, payload, monkeypatch, claimed=claimed, mismatch=mismatch,
        )
        with capture_sql(get_engine()) as replay_sql:
            replay = await client.post("/internal/tasks", json=payload.model_dump(mode="json"))
    assert first.json()["data"]["status"] == "QUEUED"
    assert replay.status_code == 200 and replay.json()["data"] == first.json()["data"]
    if mismatch:
        assert late.status_code == 409 and late.json()["code"] == "IDEMPOTENCY_MISMATCH"
    else:
        assert late.status_code == 200 and late.json()["data"] == first.json()["data"]
    assert publishes == [(WAKEUP_CHANNEL_TASK, Wakeup.SUBMITTED.value)]
    assert len(replay_sql) == 1 and "task_submission" in replay_sql[0]
    assert sum(sql.startswith("SAVEPOINT ") for sql in initial) == 1
    assert sum(sql.startswith("SAVEPOINT ") for sql in raced) == 1
    assert sum("task.task_submission" in sql for sql in initial) == 2
    assert sum("task.task_submission" in sql for sql in raced) == (1 if mismatch else 3)
    await _assert_admitted(tenant, payload, first)


@pytest.mark.parametrize("operation", [False, True])
async def test_execution_without_receipt_requires_original_identity_before_first_admission(
    tenant: TenantContext, operation: bool, notifier: RecordingNotifier,
) -> None:
    payload = _submission(tenant, operation=operation)
    async with tenant.session_factory() as session, session.begin():
        stored = await TaskService(session).create(payload)
    original = payload.model_dump(mode="json")
    wrong: list[dict[str, object]] = [{"input": {"customers": ["B"]}}, {"agent_id": str(uuid.uuid4())}]
    if operation:
        wrong.append({"runtime_operation": None})
    else:
        wrong.extend([
            {"actor_user_id": str(uuid.uuid4())},
            {"runtime_operation": {
                "source_run_id": str(payload.source_run_id), "operation_id": str(uuid.uuid4()),
                "source_tool_call_id": "changed", "completion_mode": "DETACH",
            }},
        ])
    async with serve_bound(app) as url, AsyncClient(base_url=url, headers=_headers(tenant)) as client:
        for mutation in wrong:
            rejected = await client.post("/internal/tasks", json={**original, **mutation})
            assert rejected.status_code == 409 and rejected.json()["code"] == "IDEMPOTENCY_MISMATCH"
        assert notifier.calls == []
        async with tenant.session_factory() as session:
            assert await session.scalar(sa.select(TaskSubmission.id).where(
                TaskSubmission.tenant_id == tenant.tenant_id,
            )) is None
        with capture_sql(get_engine()) as statements:
            first = await client.post("/internal/tasks", json=original)
        if not operation:
            assert sum(sql.startswith("SELECT ") for sql in statements) == 2
        replay = await client.post("/internal/tasks", json=original)
        assert first.status_code == replay.status_code == 200
        assert first.json()["data"] == replay.json()["data"]
        assert first.json()["data"]["task_id"] == str(stored.id)
        assert notifier.calls == [Wakeup.SUBMITTED]
        await _assert_admitted(tenant, payload, first)


@pytest.mark.parametrize("changed", ["conversation", "model", "budget"])
async def test_unreceipted_submission_checks_original_route_and_effective_snapshot(
    tenant: TenantContext, notifier: RecordingNotifier, changed: str,
) -> None:
    payload = _submission(tenant, operation=False)
    async with tenant.session_factory() as session, session.begin():
        task = await TaskService(session).create(payload)
    wrong = payload.model_dump(mode="json")
    if changed == "conversation":
        wrong["delivery_route"]["external_conversation_id"] = "different"
    else:
        snapshot = wrong["execution_snapshot"]
        if changed == "model":
            snapshot["model"]["key"] = "different"
        else:
            snapshot["budget"]["max_tokens"] += 1
            wrong["snapshot_hash"] = snapshot_hash(snapshot)
    async with serve_bound(app) as url, AsyncClient(base_url=url, headers=_headers(tenant)) as client:
        with capture_sql(get_engine()) as statements:
            rejected = await client.post("/internal/tasks", json=wrong)
        assert rejected.status_code == 409 and rejected.json()["code"] == "IDEMPOTENCY_MISMATCH"
        assert sum(sql.startswith("SELECT ") for sql in statements) == 2
        assert not any(sql.startswith(("INSERT ", "UPDATE ", "DELETE ")) for sql in statements)
        assert notifier.calls == []
        first = await client.post("/internal/tasks", json=payload.model_dump(mode="json"))
    assert first.status_code == 200 and first.json()["data"]["task_id"] == str(task.id)
    assert notifier.calls == [Wakeup.SUBMITTED]
    await _assert_admitted(tenant, payload, first)


async def test_unreceipted_retry_uses_original_platform_values_without_route_lookup(
    tenant: TenantContext, notifier: RecordingNotifier,
) -> None:
    class Settings:
        async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
            return PlatformSettingsSnapshot(1, {
                "egress": {"enabled": True, "rules_json": "[]"}, "task": {"execution_timeout_sec": 97},
            })

    payload = create_task_payload(tenant, with_route=False)
    async with tenant.session_factory() as session, session.begin():
        task = await TaskService(session, settings_client=Settings()).create(payload)
    assert task.execution_snapshot_json["egress_enabled"] is True
    assert task.execution_snapshot_json["budget"]["execution_timeout_sec"] == 97
    assert task.snapshot_hash != payload.snapshot_hash
    async with serve_bound(app) as url, AsyncClient(base_url=url, headers=_headers(tenant)) as client:
        with capture_sql(get_engine()) as statements:
            first = await client.post("/internal/tasks", json=payload.model_dump(mode="json"))
    assert first.status_code == 200 and first.json()["data"]["task_id"] == str(task.id)
    assert first.json()["data"]["snapshot_hash"] == task.snapshot_hash
    assert sum(sql.startswith("SELECT ") for sql in statements) == 2
    assert not any("task.delivery_route" in sql for sql in statements)
    assert notifier.calls == [Wakeup.SUBMITTED]


async def test_execution_insert_race_rolls_back_a_different_route_before_admission(
    tenant: TenantContext, notifier: RecordingNotifier, monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _submission(tenant, operation=False)
    resolve = TaskService._resolve_route
    winner: TaskExecution | None = None

    async def create_after_precheck(service: TaskService, request: CreateTaskRequest) -> uuid.UUID | None:
        nonlocal winner
        if request is not payload:
            async with tenant.session_factory() as session, session.begin():
                winner = await TaskService(session).create(payload)
        return await resolve(service, request)

    monkeypatch.setattr(TaskService, "_resolve_route", create_after_precheck)
    wrong = payload.model_dump(mode="json")
    wrong["delivery_route"]["bot_id"] = "different"
    async with serve_bound(app) as url, AsyncClient(base_url=url, headers=_headers(tenant)) as client:
        rejected = await client.post("/internal/tasks", json=wrong)
        assert winner is not None
        assert rejected.status_code == 409 and rejected.json()["code"] == "IDEMPOTENCY_MISMATCH"
        assert notifier.calls == []
        async with tenant.session_factory() as session:
            routes = await session.scalars(sa.select(DeliveryRoute.id).where(
                DeliveryRoute.tenant_id == tenant.tenant_id,
            ))
            assert routes.all() == [winner.immediate_route_id]
            assert await session.scalar(sa.select(TaskSubmission.id).where(
                TaskSubmission.tenant_id == tenant.tenant_id,
            )) is None
        first = await client.post("/internal/tasks", json=payload.model_dump(mode="json"))
    assert first.status_code == 200 and notifier.calls == [Wakeup.SUBMITTED]
    await _assert_admitted(tenant, payload, first)


@pytest.mark.parametrize("write", [
    "INSERT INTO task.task_execution ", "INSERT INTO task.task_event ", "INSERT INTO task.task_delivery ",
    "UPDATE task.runtime_operation ", "INSERT INTO task.task_submission ",
])
async def test_failed_task_creation_rolls_back_every_write(
    client: AsyncClient, tenant: TenantContext, notifier: RecordingNotifier, write: str,
) -> None:
    payload = _submission(tenant, operation=True)
    body = payload.model_dump(mode="json")
    engine = get_engine().sync_engine

    def fail_write(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
        if sql.startswith(write):
            raise RuntimeError("injected after write")

    sa.event.listen(engine, "after_cursor_execute", fail_write)
    try:
        with pytest.raises(RuntimeError, match="injected after write"):
            await client.post("/internal/tasks", json=body, headers=_headers(tenant))
    finally:
        sa.event.remove(engine, "after_cursor_execute", fail_write)
    assert notifier.calls == []
    writes = (TaskExecution, TaskEvent, TaskDelivery, RuntimeOperation, TaskSubmission, DeliveryRoute)
    async with tenant.session_factory() as session:
        for entity in writes:
            query = sa.select(entity.id).where(entity.tenant_id == tenant.tenant_id)
            assert await session.scalar(query) is None
    first = await client.post("/internal/tasks", json=body, headers=_headers(tenant))
    assert first.status_code == 200 and notifier.calls == [Wakeup.SUBMITTED]
    await _assert_admitted(tenant, payload, first)


@pytest.mark.parametrize("hidden", [True, False])
async def test_only_the_receipt_unique_conflict_with_a_visible_winner_can_replay(
    tenant: TenantContext, client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
    notifier: RecordingNotifier, hidden: bool,
) -> None:
    payload = _submission(tenant, operation=False)
    body = payload.model_dump(mode="json")
    create, lookup = TaskService.create, TaskSubmissionService._find_row
    entered = committed = False

    async def commit_first(service: TaskService, request: CreateTaskRequest) -> TaskExecution:
        nonlocal entered, committed
        if not entered:
            entered = True
            winner = await client.post("/internal/tasks", json=body, headers=_headers(tenant))
            assert winner.status_code == 200
            committed = True
        return await create(service, request)

    async def find(
        service: TaskSubmissionService, tenant_id: str, key: str, endpoint: SubmissionEndpoint,
    ) -> TaskSubmission | None:
        if committed and hidden:
            async with tenant.session_factory() as session, session.begin():
                await session.execute(sa.update(TaskSubmission).where(
                    TaskSubmission.tenant_id == tenant_id, TaskSubmission.idempotency_key == key,
                ).values(is_deleted=True))
        return await lookup(service, tenant_id, key, endpoint)

    def invalidate(_mapper: object, _connection: object, row: TaskSubmission) -> None:
        if committed and not hidden:
            del row.actor_user_id  # force a real NOT NULL violation while a valid receipt exists

    monkeypatch.setattr(TaskService, "create", commit_first)
    monkeypatch.setattr(TaskSubmissionService, "_find_row", find)
    sa.event.listen(TaskSubmission, "before_insert", invalidate)
    try:
        with pytest.raises(IntegrityError) as failed:
            await client.post("/internal/tasks", json=body, headers=_headers(tenant))
    finally:
        sa.event.remove(TaskSubmission, "before_insert", invalidate)
    assert is_unique_violation(failed.value, UNIQUE_SUBMISSION_INDEX) == hidden
    assert notifier.calls == [Wakeup.SUBMITTED]


@pytest.mark.parametrize("committed", [False, True])
async def test_rollback_or_lost_reply_with_a_second_request_already_in_progress(
    tenant: TenantContext, client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
    publishes: list[tuple[str, str]], committed: bool,
) -> None:
    pending, competing = asyncio.Event(), asyncio.Event()
    payload = _submission(tenant, operation=False)
    body = payload.model_dump(mode="json")
    commit, create = tasks.commit_and_wake, TaskService.create

    async def interrupt(session: AsyncSession, request: Request, purpose: Wakeup | None) -> None:
        if pending.is_set():
            return await commit(session, request, purpose)
        pending.set()
        await asyncio.wait_for(competing.wait(), 5)
        if committed:
            await commit(session, request, purpose)
        raise RuntimeError("request interrupted")

    async def after_precheck(service: TaskService, request: CreateTaskRequest) -> TaskExecution:
        if pending.is_set():
            competing.set()
        return await create(service, request)

    monkeypatch.setattr(tasks, "commit_and_wake", interrupt)
    monkeypatch.setattr(TaskService, "create", after_precheck)
    first = asyncio.create_task(client.post("/internal/tasks", json=body, headers=_headers(tenant)))
    await asyncio.wait_for(pending.wait(), 5)
    second = await client.post("/internal/tasks", json=body, headers=_headers(tenant))
    with pytest.raises(RuntimeError, match="request interrupted"):
        await first
    replay = await client.post("/internal/tasks", json=body, headers=_headers(tenant))
    assert second.status_code == replay.status_code == 200
    assert replay.json()["data"] == second.json()["data"]
    assert publishes == [(WAKEUP_CHANNEL_TASK, Wakeup.SUBMITTED.value)]
    await _assert_admitted(tenant, payload, second)
