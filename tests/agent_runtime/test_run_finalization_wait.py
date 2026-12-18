"""Bounded terminal wait before RUN_BUSY for a new message in the same conversation."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from muad_agent_runtime.application.event_tail_hub import EventTailHub
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    RunRecord,
    RuntimeSnapshot,
)
from muad_contracts import ResolveDefinitionResponse, RunStatus

from agent_runtime.conftest import TenantContext, parse_sse

ENTRY_ID = uuid.uuid4()


def _payload(tenant: TenantContext, text: str = "next message") -> dict[str, object]:
    return {
        "agent_id": str(tenant.agent_id),
        "platform_user_id": str(tenant.platform_user_id),
        "channel": {
            "type": "WECOM",
            "entry_id": str(ENTRY_ID),
            "bot_id": "bot-1",
            "external_conversation_id": "ext-1",
        },
        "message": {"id": f"msg-{uuid.uuid4()}", "type": "text", "text": text},
    }


async def _insert_running(
    tenant: TenantContext,
    status: str = "RUNNING",
    *,
    resolved: ResolveDefinitionResponse | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    async with get_session_factory()() as session:
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
            channel_account_id=ENTRY_ID,
            external_thread_id="ext-1",
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=status,
            input_text="previous message",
            start_time=datetime.now(UTC),
            deadline_at=datetime.now(UTC) + timedelta(minutes=2),
            trace_id=uuid.uuid4().hex,
            cancel_requested=False,
        )
        session.add(run)
        await session.flush()
        if resolved is not None:
            from muad_agent_runtime.application.run_service import snapshot_policy
            from muad_agent_runtime.infrastructure.models.runtime import RuntimeSnapshot

            snapshot = RuntimeSnapshot(
                tenant_id=tenant.tenant_id,
                run_id=run.id,
                schema_version=1,
                agent_revision=resolved.agent.revision,
                model_revision=resolved.model.revision,
                agent_json=resolved.agent.model_dump(mode="json"),
                model_json=resolved.model.model_dump(mode="json"),
                skill_catalog_json=[skill.model_dump(mode="json") for skill in resolved.skills],
                mcp_catalog_json=[],
                policy_json=snapshot_policy(),
                prompt_template_version="1",
                content_hash="sha256:" + "0" * 64,
            )
            session.add(snapshot)
            await session.flush()
            run.snapshot_id = snapshot.id
        await session.commit()
        return conversation.id, run.id


async def _set_status(run_id: uuid.UUID, status: str) -> None:
    async with get_session_factory()() as session:
        row = await session.get(RunRecord, run_id)
        assert row is not None
        row.status = status
        await session.commit()


async def _status(run_id: uuid.UUID) -> str:
    async with get_session_factory()() as session:
        return str(await session.scalar(sa.select(RunRecord.status).where(RunRecord.id == run_id)))


async def _run_ids(tenant: TenantContext) -> list[uuid.UUID]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(
                sa.select(RunRecord.id)
                .where(RunRecord.tenant_id == tenant.tenant_id)
                .order_by(RunRecord.start_time, RunRecord.id)
            )
        )


async def _user_messages(tenant: TenantContext, run_id: uuid.UUID) -> list[str]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(
                sa.select(CanonicalEvent.payload_json["text"].astext).where(
                    CanonicalEvent.tenant_id == tenant.tenant_id,
                    CanonicalEvent.run_id == run_id,
                    CanonicalEvent.event_type == "USER_MESSAGE",
                )
            )
        )


async def test_finalizing_run_accepts_the_next_message_as_a_new_run(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正文已展示、RUN_COMPLETED 尚未提交：等待到终态后按新消息受理。"""
    monkeypatch.setenv("RUN_FINALIZATION_WAIT_MS", "400")
    conversation_id, previous_run_id = await _insert_running(tenant)
    from muad_agent_runtime.application.run_service import RunService

    original_materials = RunService._admission_materials
    transaction_states: list[bool] = []

    async def checked_materials(self, request, tenant_id):
        transaction_states.append(self._session.in_transaction())
        return await original_materials(self, request, tenant_id)

    monkeypatch.setattr(RunService, "_admission_materials", checked_materials)

    async def finish() -> None:
        await asyncio.sleep(0.15)
        await _set_status(previous_run_id, "COMPLETED")

    task = asyncio.create_task(finish())
    try:
        response = await client.post(
            "/v1/runs",
            json=_payload(tenant, "after final answer"),
            headers={"X-Tenant-Id": tenant.tenant_id},
        )
    finally:
        await task

    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    assert events[0]["type"] == "run.created"
    assert events[0]["data"]["resumed"] is False
    new_run_id = uuid.UUID(events[0]["run_id"])
    assert new_run_id != previous_run_id
    assert set(await _run_ids(tenant)) == {previous_run_id, new_run_id}
    assert await _user_messages(tenant, new_run_id) == ["after final answer"]
    assert await _user_messages(tenant, previous_run_id) == []
    assert await _status(previous_run_id) == "COMPLETED"
    async with get_session_factory()() as session:
        pointer = await session.scalar(
            sa.select(Conversation.last_run_id).where(Conversation.id == conversation_id)
        )
    assert pointer == new_run_id, "等待终态后新建的 Run 必须同步会话指针"
    assert transaction_states == [False], "补取 Console 材料前必须先结束读事务"


async def test_really_busy_run_rejects_without_writing_the_new_message(
    client: AsyncClient,
    tenant: TenantContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仍在 RUNNING：有界等待耗尽后明确未处理，不写 USER_MESSAGE、不建 Run。"""
    monkeypatch.setenv("RUN_FINALIZATION_WAIT_MS", "100")
    _conversation_id, previous_run_id = await _insert_running(tenant)

    started = time.monotonic()
    response = await client.post(
        "/v1/runs",
        json=_payload(tenant, "should not be handled"),
        headers={"X-Tenant-Id": tenant.tenant_id},
    )
    elapsed = time.monotonic() - started

    assert response.status_code == 409
    assert response.json()["code"] == "RUN_BUSY"
    assert elapsed < 2.0
    assert await _run_ids(tenant) == [previous_run_id]
    assert await _user_messages(tenant, previous_run_id) == []


async def test_run_becoming_waiting_input_during_wait_is_not_used_as_answer(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等待期间旧 Run 才进入 WAITING_INPUT：消息发出时问题还不存在，不能当答案。"""
    monkeypatch.setenv("RUN_FINALIZATION_WAIT_MS", "400")
    _conversation_id, previous_run_id = await _insert_running(
        tenant, resolved=resolved
    )

    async def wait_for_input() -> None:
        await asyncio.sleep(0.15)
        await _set_status(previous_run_id, "WAITING_INPUT")

    task = asyncio.create_task(wait_for_input())
    try:
        response = await client.post(
            "/v1/runs",
            json=_payload(tenant, "a message sent before the question"),
            headers={"X-Tenant-Id": tenant.tenant_id},
        )
    finally:
        await task

    assert response.status_code == 409
    assert response.json()["code"] == "RUN_BUSY"
    assert await _run_ids(tenant) == [previous_run_id]
    assert await _user_messages(tenant, previous_run_id) == []


async def test_waiting_tool_is_busy_without_polling_the_finalization_budget(
    client: AsyncClient,
    tenant: TenantContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工具等待由结果驱动，不可能在终态窗口结束；不能每个新消息都轮询 1 秒。"""
    monkeypatch.setenv("RUN_FINALIZATION_WAIT_MS", "400")
    _conversation_id, previous_run_id = await _insert_running(tenant, status="WAITING_TOOL")

    started = time.monotonic()
    response = await client.post(
        "/v1/runs",
        json=_payload(tenant, "while tool is running"),
        headers={"X-Tenant-Id": tenant.tenant_id},
    )
    elapsed = time.monotonic() - started

    assert response.status_code == 409
    assert response.json()["code"] == "RUN_BUSY"
    assert elapsed < 0.8, "WAITING_TOOL 不应消耗终态等待预算"
    assert await _run_ids(tenant) == [previous_run_id]
    assert await _user_messages(tenant, previous_run_id) == []


async def test_finalization_longer_than_500ms_is_accepted_within_budget(
    client: AsyncClient,
    tenant: TenantContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预算 1200ms 时，650ms 才提交的终态仍必须等到；不能写死 500ms 提前拒绝。"""
    monkeypatch.setenv("RUN_FINALIZATION_WAIT_MS", "1200")
    _conversation_id, previous_run_id = await _insert_running(tenant)

    async def finish_late() -> None:
        await asyncio.sleep(0.65)
        await _set_status(previous_run_id, "COMPLETED")

    task = asyncio.create_task(finish_late())
    try:
        response = await client.post(
            "/v1/runs",
            json=_payload(tenant, "after slow finalization"),
            headers={"X-Tenant-Id": tenant.tenant_id},
        )
    finally:
        await task

    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    assert events[0]["data"]["resumed"] is False
    assert uuid.UUID(events[0]["run_id"]) != previous_run_id


async def test_committed_terminal_wakes_the_wait_instead_of_burning_the_budget(
    client: AsyncClient,
    tenant: TenantContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """提交后唤醒：终态落库后立即受理新消息，不再睡满整段预算。"""
    from muad_agent_runtime.application.event_tail_hub import ChangeWaiter, get_event_tail_hub

    monkeypatch.setenv("RUN_FINALIZATION_WAIT_MS", "2000")
    conversation_id, previous_run_id = await _insert_running(tenant)
    waiting = asyncio.Event()
    original_wait = ChangeWaiter.wait
    notified_at: float | None = None

    async def observe_wait(self: ChangeWaiter, timeout_sec: float) -> bool:
        nonlocal notified_at
        waiting.set()
        notified = await original_wait(self, timeout_sec)
        if notified:
            notified_at = time.monotonic()
        return notified

    monkeypatch.setattr(ChangeWaiter, "wait", observe_wait)

    async def finish_and_wake() -> float:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        await _set_status(previous_run_id, "COMPLETED")
        committed_at = time.monotonic()
        await get_event_tail_hub().publish(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation_id,
            state_change=True,
        )
        return committed_at

    task = asyncio.create_task(finish_and_wake())
    try:
        response = await client.post(
            "/v1/runs",
            json=_payload(tenant, "after committed finalization"),
            headers={"X-Tenant-Id": tenant.tenant_id},
        )
    finally:
        committed_at = await task

    # HTTP 客户端会读完整条 SSE 流，新 Run 的执行时间不属于上一个 Run 的唤醒延迟。
    assert notified_at is not None, "等待者必须收到终态通知，不能靠超时补查通过"
    assert 0 <= notified_at - committed_at < 1.0, "提交后应及时唤醒等待者"
    assert response.status_code == 200, response.text
    first = parse_sse(response.text)[0]
    assert first["data"]["resumed"] is False
    assert uuid.UUID(first["run_id"]) != previous_run_id
    assert await _status(previous_run_id) == "COMPLETED"


async def test_terminal_notice_arriving_during_first_read_is_consumed() -> None:
    hub = EventTailHub()
    tenant_id, conversation_id, run_id = "tenant-wake", uuid.uuid4(), uuid.uuid4()
    reads = 0

    async def read(_run_id: uuid.UUID, _tenant_id: str) -> RunStatus:
        nonlocal reads
        reads += 1
        if reads == 1:
            await hub.publish(tenant_id=tenant_id, conversation_id=conversation_id, state_change=True)
            return RunStatus.RUNNING
        return RunStatus.COMPLETED

    service = SimpleNamespace(
        _tail_hub=hub,
        _read_run_status=read,
        _settings=SimpleNamespace(run_finalization_wait_ms=2000),
    )
    status = await asyncio.wait_for(
        RunService._await_run_boundary(service, run_id, tenant_id, conversation_id=conversation_id),
        timeout=0.5,
    )
    assert status == RunStatus.COMPLETED
    assert reads == 2


async def test_ordinary_stream_hints_do_not_add_status_queries() -> None:
    hub = EventTailHub()
    tenant_id, conversation_id, run_id = "tenant-delta", uuid.uuid4(), uuid.uuid4()
    first_read = asyncio.Event()
    reads = 0

    async def read(_run_id: uuid.UUID, _tenant_id: str) -> RunStatus:
        nonlocal reads
        reads += 1
        first_read.set()
        return RunStatus.RUNNING

    service = SimpleNamespace(
        _tail_hub=hub,
        _read_run_status=read,
        _settings=SimpleNamespace(run_finalization_wait_ms=250),
    )
    wait = asyncio.create_task(
        RunService._await_run_boundary(service, run_id, tenant_id, conversation_id=conversation_id)
    )
    await first_read.wait()
    for _ in range(12):
        await hub.publish(tenant_id=tenant_id, conversation_id=conversation_id)
        await asyncio.sleep(0.005)
    assert await wait == RunStatus.RUNNING
    assert reads == 2


async def test_push_admission_replays_rejection_after_run_finishes(
    client: AsyncClient, tenant: TenantContext,
) -> None:
    conversation_id, run_id = await _insert_running(tenant, "WAITING_TOOL")
    payload = {**_payload(tenant, "try once"), "conversation_id": str(conversation_id)}
    headers = {"X-Tenant-Id": tenant.tenant_id}

    rejected = await client.post("/v1/runs", json=payload, headers=headers)
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "RUN_BUSY"
    await _set_status(run_id, "COMPLETED")

    replayed = await client.post("/v1/runs", json=payload, headers=headers)
    assert replayed.status_code == 409
    assert replayed.json()["code"] == "RUN_BUSY"
    assert await _run_ids(tenant) == [run_id]

    next_message = {**_payload(tenant, "new message"), "conversation_id": str(conversation_id)}
    created = await client.post("/v1/runs", json=next_message, headers=headers)
    assert created.status_code == 200, created.text


async def test_rejection_persistence_failure_keeps_the_business_error(
    client: AsyncClient, tenant: TenantContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """结论落库失败只能丢掉“可重放”，不能把 RUN_BUSY 变成 500 并烧掉重试预算。"""
    from muad_agent_runtime.application.run_submission import RunSubmissionService

    conversation_id, run_id = await _insert_running(tenant, "WAITING_TOOL")

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise sa.exc.SQLAlchemyError("submission store down")

    monkeypatch.setattr(RunSubmissionService, "record_rejection_in", broken)
    response = await client.post(
        "/v1/runs",
        json={**_payload(tenant, "try once"), "conversation_id": str(conversation_id)},
        headers={"X-Tenant-Id": tenant.tenant_id},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "RUN_BUSY"
    assert await _run_ids(tenant) == [run_id]


async def test_old_run_ending_between_precheck_and_admission_still_creates_a_run(
    client: AsyncClient,
    tenant: TenantContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检看到活跃 Run、进入受理循环前它就终态：不能把 None 材料带进建 Run。"""
    _conversation_id, previous_run_id = await _insert_running(tenant)
    from muad_agent_runtime.application.run_service import RunService

    original_active = RunService._active_run
    calls = 0

    async def ending_between(self, conversation_id):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        if calls == 1:
            return await original_active(self, conversation_id)
        if calls == 2:
            # 模拟旧 Run 在预检之后、受理循环首轮读之前提交终态（真实状态，不只是替身）。
            await _set_status(previous_run_id, "COMPLETED")
        return None

    monkeypatch.setattr(RunService, "_active_run", ending_between)
    response = await client.post(
        "/v1/runs",
        json=_payload(tenant, "old run ended in between"),
        headers={"X-Tenant-Id": tenant.tenant_id},
    )

    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    assert events[0]["data"]["resumed"] is False
    new_run_id = uuid.UUID(events[0]["run_id"])
    assert new_run_id != previous_run_id
    assert await _user_messages(tenant, new_run_id) == ["old run ended in between"]


async def test_run_created_after_precheck_is_not_answered_by_the_earlier_message(
    client: AsyncClient,
    tenant: TenantContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检看到 A RUNNING，写事务首轮却读到 B WAITING_INPUT：这条消息不是 B 的答案。"""
    conversation_id, previous_run_id = await _insert_running(tenant)
    new_run_id = uuid.uuid4()
    from muad_agent_runtime.application.run_service import RunService

    original_active = RunService._active_run
    calls = 0

    async def active_then_replaced(self, conversation_id):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        if calls == 1:
            return await original_active(self, conversation_id)
        if calls == 2:
            await _set_status(previous_run_id, "COMPLETED")
            async with get_session_factory()() as session:
                session.add(
                    RunRecord(
                        id=new_run_id,
                        tenant_id=tenant.tenant_id,
                        conversation_id=conversation_id,
                        user_id=tenant.platform_user_id,
                        agent_id=tenant.agent_id,
                        status="WAITING_INPUT",
                        input_text="new question",
                        start_time=datetime.now(UTC),
                        deadline_at=datetime.now(UTC) + timedelta(minutes=2),
                        trace_id=uuid.uuid4().hex,
                        cancel_requested=False,
                    )
                )
                await session.commit()
            return await original_active(self, conversation_id)
        return await original_active(self, conversation_id)

    monkeypatch.setattr(RunService, "_active_run", active_then_replaced)
    response = await client.post(
        "/v1/runs",
        json=_payload(tenant, "message sent before the new question"),
        headers={"X-Tenant-Id": tenant.tenant_id},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "RUN_BUSY"
    assert await _user_messages(tenant, new_run_id) == []


async def test_new_active_run_during_wait_is_not_answered_by_the_earlier_message(
    client: AsyncClient,
    tenant: TenantContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等待旧 Run 终态期间另一条 Run 抢先挂起：先前消息不是它的答案。"""
    monkeypatch.setenv("RUN_FINALIZATION_WAIT_MS", "600")
    conversation_id, previous_run_id = await _insert_running(tenant)
    new_run_id = uuid.uuid4()

    async def replace_run() -> None:
        await asyncio.sleep(0.15)
        await _set_status(previous_run_id, "COMPLETED")
        async with get_session_factory()() as session:
            run = RunRecord(
                id=new_run_id,
                tenant_id=tenant.tenant_id,
                conversation_id=conversation_id,
                user_id=tenant.platform_user_id,
                agent_id=tenant.agent_id,
                status="WAITING_INPUT",
                input_text="new question",
                start_time=datetime.now(UTC),
                deadline_at=datetime.now(UTC) + timedelta(minutes=2),
                trace_id=uuid.uuid4().hex,
                cancel_requested=False,
            )
            session.add(run)
            await session.flush()
            snapshot = RuntimeSnapshot(
                tenant_id=tenant.tenant_id,
                run_id=run.id,
                schema_version=1,
                agent_revision=1,
                model_revision=1,
                agent_json={},
                model_json={},
                skill_catalog_json=[],
                mcp_catalog_json=[],
                policy_json={},
                prompt_template_version="1",
                content_hash="sha256:" + "0" * 64,
            )
            session.add(snapshot)
            await session.flush()
            run.snapshot_id = snapshot.id
            await session.commit()

    task = asyncio.create_task(replace_run())
    try:
        response = await client.post(
            "/v1/runs",
            json=_payload(tenant, "message sent before the new question"),
            headers={"X-Tenant-Id": tenant.tenant_id},
        )
    finally:
        await task

    assert response.status_code == 409
    assert response.json()["code"] == "RUN_BUSY"
    assert await _user_messages(tenant, new_run_id) == []
