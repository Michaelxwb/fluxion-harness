"""TASK-014: failed finalize writes one append_many batch and one last_seq update."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from muad_agent_core.agent import RunnerEmptyReply, RunnerModelError
from muad_agent_core.model.errors import ModelOutcomeUnknown
from muad_agent_runtime.application import run_service as run_service_module
from muad_agent_runtime.application.async_tools.continuation_service import (
    ExecutionLifecycle,
    bind_execution_lifecycle,
    reset_execution_lifecycle,
)
from muad_agent_runtime.application.async_tools.control_dispatcher import _admit
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.public_events import project_public_stream_event
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.application.run_service import RunService
from muad_agent_runtime.application.run_submission import RunSubmissionService
from muad_agent_runtime.infrastructure import db as runtime_db
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.async_tools import ToolOperation
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    ChannelNotification,
    ChannelNotificationFeed,
    Conversation,
    RunRecord,
    RunSubmission,
)
from muad_contracts import CompletionMode, OperationStatus, RunStatus
from muad_contracts.platform_settings import NullPlatformSettingsClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.conftest import FakeResolveClient, TenantContext
from tests.sql_capture import capture_sql

pytestmark = pytest.mark.integration
ENTRY_ID = uuid.uuid4()
INSTANCE = "instance-a"


@dataclass(frozen=True)
class SeededRun:
    run_id: uuid.UUID
    conversation_id: uuid.UUID
    submission_id: uuid.UUID
    user_id: uuid.UUID


async def _seed_run(tenant: TenantContext, *, counter: int = 2) -> SeededRun:
    now = datetime.now(UTC)
    factory = get_session_factory()
    async with factory() as session, session.begin():
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
            channel_account_id=ENTRY_ID,
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=RunStatus.RUNNING,
            input_text="fail",
            trace_id=uuid.uuid4().hex,
            lease_owner=INSTANCE,
            execution_epoch=1,
            lease_until=now + timedelta(minutes=5),
            deadline_at=now + timedelta(minutes=10),
            start_time=now,
        )
        session.add(run)
        await session.flush()
        submission = await RunSubmissionService(factory).record_in(
            session,
            tenant_id=tenant.tenant_id,
            idempotency_key=f"failed-{uuid.uuid4()}",
            endpoint="create-run",
            actor_user_id=tenant.platform_user_id,
            run_id=run.id,
            conversation_id=conversation.id,
            request_fingerprint="sha256:" + "b" * 64,
        )
        await session.execute(
            text(
                "INSERT INTO runtime.run_admission_counter"
                " (tenant_id, scope_type, scope_key, open_run_count)"
                " VALUES (:tenant_id, 'USER', :scope_key, :count)"
                " ON CONFLICT (tenant_id, scope_type, scope_key)"
                " DO UPDATE SET open_run_count = EXCLUDED.open_run_count"
            ).bindparams(
                tenant_id=tenant.tenant_id,
                scope_key=str(tenant.platform_user_id),
                count=counter,
            )
        )
        return SeededRun(run.id, conversation.id, submission.id, tenant.platform_user_id)


def _service(session: Any, fake_resolve: FakeResolveClient) -> RunService:
    return RunService(
        session,
        fake_resolve,
        INSTANCE,
        NullPlatformSettingsClient(),
        supervisor=ExecutionSupervisor(),
    )


async def _counter(tenant_id: str) -> int:
    async with get_session_factory()() as session:
        value = await session.scalar(
            text(
                "SELECT open_run_count FROM runtime.run_admission_counter"
                " WHERE tenant_id = :tenant_id AND scope_type = 'USER'"
            ),
            {"tenant_id": tenant_id},
        )
    return int(value or 0)


async def _assert_failed_state(tenant: TenantContext, seed: SeededRun) -> RunRecord:
    factory = get_session_factory()
    async with factory() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None and run.status == "FAILED"
        assert run.admission_released_at is not None and run.lease_owner is None
        events = list(
            await session.scalars(
                select(CanonicalEvent)
                .where(CanonicalEvent.run_id == seed.run_id)
                .order_by(CanonicalEvent.seq)
            )
        )
        assert [(e.seq, e.event_type, e.stream_type) for e in events] == [
            (1, "ASSISTANT_MESSAGE", None),
            (2, "ASSISTANT_DELTA", "message.delta"),
            (3, "RUN_FAILED", "run.failed"),
        ]
        conversation = await session.get(Conversation, seed.conversation_id)
        assert conversation is not None and conversation.last_seq == 3
        submission = await session.get(RunSubmission, seed.submission_id)
        assert submission is not None and submission.status == "CLOSED"
        assert submission.last_seq == 3
        notifications = list(
            await session.scalars(
                select(ChannelNotification).where(ChannelNotification.run_id == seed.run_id)
            )
        )
        assert len(notifications) == 1
        feed = await session.scalar(
            select(ChannelNotificationFeed).where(
                ChannelNotificationFeed.tenant_id == tenant.tenant_id,
                ChannelNotificationFeed.user_id == seed.user_id,
            )
        )
        assert feed is not None and feed.last_seq == 1
    return run


def _assert_failed_writes(statements: list[str]) -> None:
    sequence_updates = [
        s
        for s in statements
        if "UPDATE runtime.conversation SET" in s and "last_seq" in s
    ]
    assert len(sequence_updates) == 1, "append_many 只能更新一次 conversation.last_seq"
    event_inserts = [s for s in statements if "INSERT INTO runtime.canonical_event" in s]
    assert len(event_inserts) <= 3
    run_updates = [s for s in statements if "UPDATE runtime.run_record" in s]
    assert len(run_updates) == 1 and "admission_released_at" in run_updates[0]
    assert not any(
        "run_continuation" in s.lower() and "FOR UPDATE" in s.upper()
        for s in statements
    ), "终态收尾不写 continuation，不应额外锁 continuation 行"
    assert len([s for s in statements if "runtime.run_admission_counter" in s]) == 1


async def _record_operation(
    session: AsyncSession, run: RunRecord, submission_id: uuid.UUID,
    mode: CompletionMode = CompletionMode.DETACH, *, admit: bool = True,
) -> uuid.UUID:
    task_id = uuid.uuid4()
    operation = ToolOperation(
        tenant_id=run.tenant_id, actor_user_id=run.user_id, run_id=run.id,
        source_tool_call_id=str(uuid.uuid4()), completion_mode=mode,
        task_snapshot_hash="sha256:" + "a" * 64, input_hash="sha256:" + "b" * 64,
        submission_json={"task_id": str(task_id)},
    )
    await EventWriter(session).append(
        tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
        event_type="TOOL_CALL_STARTED", stream_type="tool.started", submission_id=submission_id,
        payload={"tool_call_id": operation.source_tool_call_id, "name": "execute"},
    )
    session.add(operation)
    await session.flush()
    if admit:
        await _admit(
            session, run, operation, {"task_id": str(task_id), "status": "QUEUED"}, datetime.now(UTC),
        )
    return task_id


@pytest.mark.parametrize(("error", "code"), [
    (ModelOutcomeUnknown(), "MODEL_CALL_OUTCOME_UNKNOWN"),
    (RunnerModelError("model unavailable"), "MODEL_UNAVAILABLE"),
    (RunnerEmptyReply("empty reply"), "MODEL_EMPTY_REPLY"),
])
async def test_model_failure_reports_only_accepted_background_tasks_once(
    tenant: TenantContext, fake_resolve: FakeResolveClient, error: Exception, code: str,
) -> None:
    seed = await _seed_run(tenant)
    factory = get_session_factory()
    async with factory.begin() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None
        task = await _record_operation(session, run, seed.submission_id)
        another = await _record_operation(session, run, seed.submission_id)
        join = await _record_operation(session, run, seed.submission_id, CompletionMode.JOIN)
        pending = await _record_operation(session, run, seed.submission_id, admit=False)
        session.add(Artifact(
            tenant_id=run.tenant_id, task_id=task, artifact_type="OUTPUT", storage_key="report.csv",
            media_type="text/csv", size=5, checksum="sha256:" + "c" * 64,
        ))
        await EventWriter(session).append(
            tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
            event_type="ASSISTANT_DELTA", stream_type="message.delta", submission_id=seed.submission_id,
            payload={"delta": "正在汇总", "reply_generation": 2},
        )
    async with factory() as session:
        service = _service(session, fake_resolve)
        event = await service._finalize_failed(run, seed.submission_id, error, agent_key="agent")
        replay = await service._finalize_failed(run, seed.submission_id, error, agent_key="agent")
        assert replay.seq == event.seq and event.type == "run.failed"
        assert event.data["error_code"] == code
        text = event.data["final_text"]
        assert isinstance(text, str) and text.startswith("正在汇总\n\n后台任务已提交")
        assert text.count(str(task)) == text.count(str(another)) == 1
        assert str(join) not in text and str(pending) not in text
        assert "回复未完成" in text and "请勿重复提交" in text and "重试" not in text
        rows = (await session.scalars(select(CanonicalEvent).where(
            CanonicalEvent.run_id == run.id, CanonicalEvent.seq >= event.seq - 2,
        ).order_by(CanonicalEvent.seq))).all()
        message, delta, failure = rows
        assert message.payload_json["text"] == text and message.payload_json["attachments"] == []
        chunk = project_public_stream_event(delta, {})
        assert chunk is not None and chunk.type == "message.delta"
        assert chunk.data.reply_generation == 2 and "正在汇总" + chunk.data.text == text
        terminal = project_public_stream_event(failure, {})
        assert terminal is not None and terminal.type == "run.error" and terminal.data.has_reply
        assert not terminal.data.retryable
        saved = await session.get(RunRecord, run.id)
        assert saved is not None and saved.status == RunStatus.FAILED
        op = await session.scalar(select(ToolOperation).where(ToolOperation.task_id == task))
        assert op is not None and not op.cancel_requested


async def test_model_failure_without_confirmed_background_task_keeps_standard_receipt(
    tenant: TenantContext, fake_resolve: FakeResolveClient,
) -> None:
    seed = await _seed_run(tenant)
    factory = get_session_factory()
    async with factory.begin() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None
        pending = await _record_operation(session, run, seed.submission_id, admit=False)
        join = await _record_operation(session, run, seed.submission_id, CompletionMode.JOIN)
        late = await _record_operation(session, run, seed.submission_id)
        other = await _record_operation(session, run, seed.submission_id)
        await session.execute(
            update(ToolOperation).where(ToolOperation.task_id == late).values(status=OperationStatus.LATE)
        )
        await session.execute(
            update(ToolOperation).where(ToolOperation.task_id == other).values(actor_user_id=uuid.uuid4())
        )
    async with factory() as session:
        event = await _service(session, fake_resolve)._finalize_failed(
            run, seed.submission_id, ModelOutcomeUnknown(), agent_key="agent",
        )
    text = event.data["final_text"]
    assert isinstance(text, str) and "执行未完成" in text and "已提交" not in text
    assert all(str(ignored) not in text for ignored in (pending, join, late, other))


async def test_model_failure_after_resume_only_receipts_current_submission(
    tenant: TenantContext, fake_resolve: FakeResolveClient,
) -> None:
    seed = await _seed_run(tenant)
    second = await _seed_run(tenant)
    factory = get_session_factory()
    async with factory.begin() as session:
        run = await session.get(RunRecord, seed.run_id)
        other = await session.get(RunRecord, second.run_id)
        assert run is not None and other is not None
        previous = await _record_operation(session, run, seed.submission_id)
        unrelated = await _record_operation(session, other, second.submission_id)
        original = await session.get(RunSubmission, seed.submission_id)
        assert original is not None
        original.status = "CLOSED"
        resumed = await RunSubmissionService(factory).record_in(
            session, tenant_id=run.tenant_id, idempotency_key=f"resume-{uuid.uuid4()}",
            endpoint=original.endpoint, actor_user_id=run.user_id, run_id=run.id,
            conversation_id=run.conversation_id, request_fingerprint="sha256:" + "d" * 64,
        )
        current = await _record_operation(session, run, resumed.id)
    async with factory() as session:
        event = await _service(session, fake_resolve)._finalize_failed(
            run, resumed.id, ModelOutcomeUnknown(), agent_key="agent",
        )
    text = event.data["final_text"]
    assert isinstance(text, str) and text.count(str(current)) == 1
    assert str(previous) not in text and str(unrelated) not in text


async def test_finalize_failed_writes_one_append_many_and_releases_once(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    seed = await _seed_run(tenant, counter=2)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        service = _service(session, fake_resolve)
        with capture_sql(runtime_db.get_engine()) as statements:
            event = await service._finalize_failed(
                run,
                seed.submission_id,
                RuntimeError("boom"),
                agent_key="agent",
            )
    assert event.type == "run.failed" and event.seq == 3
    _assert_failed_writes(statements)

    run = await _assert_failed_state(tenant, seed)
    assert await _counter(tenant.tenant_id) == 1

    replay = await service._finalize_failed(
        run,
        seed.submission_id,
        RuntimeError("again"),
        agent_key="agent",
    )
    assert replay.seq == event.seq
    assert await _counter(tenant.tenant_id) == 1
    async with get_session_factory()() as session:
        assert await session.scalar(
            select(func.count())
            .select_from(CanonicalEvent)
            .where(CanonicalEvent.run_id == seed.run_id)
        ) == 3
        assert await session.scalar(
            select(func.count())
            .select_from(ChannelNotification)
            .where(ChannelNotification.run_id == seed.run_id)
        ) == 1


async def test_finalize_failed_rolls_back_terminal_admission_and_events_together(
    tenant: TenantContext, fake_resolve: FakeResolveClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed_run(tenant, counter=2)

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("notification failed")

    monkeypatch.setattr(run_service_module, "write_run_notification", _boom)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        service = _service(session, fake_resolve)
        with pytest.raises(RuntimeError, match="notification failed"):
            await service._finalize_failed(
                run,
                seed.submission_id,
                RuntimeError("boom"),
                agent_key="agent",
            )
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None and run.status == "RUNNING"
        assert run.admission_released_at is None
        assert await session.scalar(
            select(func.count())
            .select_from(CanonicalEvent)
            .where(CanonicalEvent.run_id == seed.run_id)
        ) == 0
        assert await session.scalar(
            select(func.count())
            .select_from(ChannelNotification)
            .where(ChannelNotification.tenant_id == tenant.tenant_id)
        ) == 0
        submission = await session.get(RunSubmission, seed.submission_id)
        assert submission is not None and submission.status == "OPEN"
        conversation = await session.get(Conversation, seed.conversation_id)
        assert conversation is not None and conversation.last_seq == 0
    assert await _counter(tenant.tenant_id) == 2


async def test_finalize_failed_retries_transient_error_once(
    tenant: TenantContext, fake_resolve: FakeResolveClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import DisconnectionError

    seed = await _seed_run(tenant, counter=2)
    original = RunService._finalize_failed_once
    calls = 0

    async def flaky(
        self: RunService,
        run: Any,
        submission_id: Any,
        exc: Any,
        *,
        agent_key: str,
        snapshot: Any = None,
    ) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise DisconnectionError("recovery in progress")
        return await original(self, run, submission_id, exc, agent_key=agent_key, snapshot=snapshot)

    monkeypatch.setattr(RunService, "_finalize_failed_once", flaky)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        service = _service(session, fake_resolve)
        event = await service._finalize_failed(
            run, seed.submission_id, RuntimeError("boom"), agent_key="agent"
        )

    assert calls == 2
    assert event.type == "run.failed"
    async with get_session_factory()() as session:
        saved = await session.get(RunRecord, seed.run_id)
        assert saved is not None and saved.status == "FAILED"
        assert saved.admission_released_at is not None
        assert await session.scalar(
            select(func.count()).select_from(CanonicalEvent).where(CanonicalEvent.run_id == seed.run_id)
        ) == 3
    assert await _counter(tenant.tenant_id) == 1


async def test_finalize_failed_two_transient_failures_leave_run_to_reaper(
    tenant: TenantContext, fake_resolve: FakeResolveClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import DisconnectionError

    seed = await _seed_run(tenant, counter=2)
    calls = 0

    async def always_down(self: RunService, *_args: Any, **_kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise DisconnectionError("recovery in progress")

    monkeypatch.setattr(RunService, "_finalize_failed_once", always_down)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        service = _service(session, fake_resolve)
        with pytest.raises(DisconnectionError):
            await service._finalize_failed(
                run, seed.submission_id, RuntimeError("boom"), agent_key="agent"
            )

    assert calls == 2
    async with get_session_factory()() as session:
        saved = await session.get(RunRecord, seed.run_id)
        assert saved is not None and saved.status == "RUNNING"
        assert saved.admission_released_at is None
        assert await session.scalar(
            select(func.count()).select_from(CanonicalEvent).where(CanonicalEvent.run_id == seed.run_id)
        ) == 0
    assert await _counter(tenant.tenant_id) == 2


def _disconnect_first_finalize(
    monkeypatch: pytest.MonkeyPatch, *, after_commit: bool
) -> list[uuid.UUID | None]:
    from sqlalchemy.exc import DisconnectionError

    original = RunService._finalize_run_once
    attempts: list[uuid.UUID | None] = []

    async def finalize(
        self: RunService,
        run: RunRecord,
        submission_id: uuid.UUID,
        final_text: str | None,
        *,
        agent_key: str,
        call_attempt_id: uuid.UUID | None = None,
    ) -> run_service_module._TerminalCommit:
        attempts.append(call_attempt_id)
        if len(attempts) == 1 and not after_commit:
            raise DisconnectionError("recovery in progress")
        result = await original(
            self, run, submission_id, final_text, agent_key=agent_key, call_attempt_id=call_attempt_id
        )
        if len(attempts) == 1 and after_commit:
            raise DisconnectionError("connection lost after commit")
        return result

    monkeypatch.setattr(RunService, "_finalize_run_once", finalize)
    return attempts


async def test_finalize_run_retries_transient_error_once(
    tenant: TenantContext, fake_resolve: FakeResolveClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed_run(tenant, counter=2)
    attempts = _disconnect_first_finalize(monkeypatch, after_commit=False)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None
        service = _service(session, fake_resolve)
        event = await service._finalize_run(
            run, seed.submission_id, "done", agent_key="agent"
        )

    assert attempts == [None, None]
    assert event.type == "run.completed"
    async with get_session_factory()() as session:
        saved = await session.get(RunRecord, seed.run_id)
        assert saved is not None and saved.status == "COMPLETED"
        assert await session.scalar(
            select(func.count()).select_from(CanonicalEvent).where(CanonicalEvent.run_id == seed.run_id)
        ) == 2
    assert await _counter(tenant.tenant_id) == 1


async def test_finalize_run_normal_path_has_no_retry_or_extra_sql(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = await _seed_run(tenant, counter=2)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, first.run_id)
        service = _service(session, fake_resolve)
        started = time.monotonic()
        with capture_sql(runtime_db.get_engine()) as normal_statements:
            event = await service._finalize_run(run, first.submission_id, "done", agent_key="agent")
        elapsed = time.monotonic() - started
    assert event.type == "run.completed"
    assert elapsed < 2.0

    second = await _seed_run(tenant, counter=2)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, second.run_id)
        service = _service(session, fake_resolve)
        with capture_sql(runtime_db.get_engine()) as once_statements:
            await service._finalize_run_once(run, second.submission_id, "done", agent_key="agent")

    assert len(normal_statements) == len(once_statements)
    assert "run_terminal_retry" not in caplog.text


async def test_finalize_run_replays_after_commit_response_lost(
    tenant: TenantContext, fake_resolve: FakeResolveClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed_run(tenant, counter=2)
    attempts = _disconnect_first_finalize(monkeypatch, after_commit=True)
    attempt = uuid.uuid4()
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        assert run is not None
        service = _service(session, fake_resolve)
        event = await service._finalize_run(
            run, seed.submission_id, "done", agent_key="agent", call_attempt_id=attempt
        )

    assert attempts == [attempt, attempt]
    assert event.type == "run.completed" and event.data["final_text"] == "done"
    async with get_session_factory()() as session:
        saved = await session.get(RunRecord, seed.run_id)
        assert saved is not None and saved.status == "COMPLETED"
        rows = (await session.scalars(
            select(CanonicalEvent)
            .where(CanonicalEvent.tenant_id == tenant.tenant_id, CanonicalEvent.run_id == seed.run_id)
            .order_by(CanonicalEvent.seq)
        )).all()
        assert [row.event_type for row in rows] == ["ASSISTANT_MESSAGE", "RUN_COMPLETED"]
        assert rows[0].payload_json["call_attempt_id"] == str(attempt)
        assert await session.scalar(
            select(func.count())
            .select_from(ChannelNotification)
            .where(ChannelNotification.run_id == seed.run_id)
        ) == 1
    assert await _counter(tenant.tenant_id) == 1


async def test_finalize_post_commit_wake_delay_does_not_fail_committed_terminal(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from muad_agent_runtime.application import run_service as run_service_module

    monkeypatch.setattr(run_service_module, "_POST_COMMIT_NOTICE_BUDGET_SEC", 0.05)
    seed = await _seed_run(tenant, counter=2)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, seed.run_id)
        service = _service(session, fake_resolve)

        async def slow_wake(*_args: Any, **_kwargs: Any) -> None:
            await asyncio.sleep(3)

        class _SlowPublisher:
            async def publish(self, **_kwargs: Any) -> None:
                await asyncio.sleep(3)

        service._wake_tail = slow_wake  # type: ignore[method-assign]
        monkeypatch.setattr(
            run_service_module, "get_notification_publisher", lambda: _SlowPublisher()
        )
        lifecycle = ExecutionLifecycle()
        token = bind_execution_lifecycle(lifecycle)
        try:
            started = time.monotonic()
            event = await service._finalize_run(
                run, seed.submission_id, "done", agent_key="agent"
            )
            elapsed = time.monotonic() - started
        finally:
            reset_execution_lifecycle(token)

    assert event.type == "run.completed"
    assert lifecycle.terminal_committed is True
    assert elapsed < 0.5, f"提交后通知不得拖垮终态结算返回：{elapsed:.3f}s"
    assert "run_post_commit_notice_failed" in caplog.text
    async with get_session_factory()() as session:
        saved = await session.get(RunRecord, seed.run_id)
        assert saved is not None and saved.status == "COMPLETED"
        assert await session.scalar(
            select(func.count()).select_from(CanonicalEvent).where(CanonicalEvent.run_id == seed.run_id)
        ) == 2
    assert await _counter(tenant.tenant_id) == 1
