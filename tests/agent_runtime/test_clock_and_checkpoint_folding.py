"""TASK-015: Runtime checkpoint max(seq) folding and single-statement PG-clock renewal."""

from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from muad_agent_core.agent.continuation import ExecutionEventBatch, RunnerCheckpoint
from muad_agent_core.model import ModelRole
from muad_agent_runtime.application.async_tools.continuation_service import (
    ExecutionLeaseLost,
    checkpoint_execution,
    claim_continuation,
    renew_execution,
    try_wait,
)
from muad_agent_runtime.application.async_tools.event_port import DurableRuntimeEventPort
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.infrastructure.models.async_tools import RunContinuation
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent

from tests.async_tool_continuations import operation, receipt, running_source
from tests.sql_capture import capture_sql

pytestmark = pytest.mark.integration


async def test_sql_capture_filters_and_detaches_on_failure(
    async_tool_database: sa.ext.asyncio.AsyncEngine,
) -> None:
    probe = sa.select(sa.literal(1).label("capture_probe"))
    async with async_tool_database.connect() as connection:
        with pytest.raises(RuntimeError, match="capture failed"):
            with capture_sql(async_tool_database, "capture_probe") as captured:
                await connection.execute(sa.select(sa.literal(2)))
                await connection.execute(probe)
                raise RuntimeError("capture failed")
        await connection.execute(probe)
    assert len(captured) == 1


async def test_renew_execution_is_single_pg_clock_update_returning(async_tool_database) -> None:
    factory, _context, _skill, run, identity = await running_source(async_tool_database)
    with capture_sql(async_tool_database) as statements:
        assert await renew_execution(factory, identity, lease_sec=60) is True
    assert len(statements) == 1
    sql = statements[0]
    assert "WITH LOCKED AS" in sql.upper()
    assert "FOR UPDATE" in sql.upper()
    assert "clock_timestamp()" in sql
    assert "UPDATE runtime.run_record" in sql
    assert "RETURNING" in sql.upper()
    async with factory() as session:
        row = await session.get(type(run), run.id)
        assert row is not None and row.lease_until is not None
        assert row.lease_until > row.start_time


def _assert_checkpoint_insert(statements: list[str]) -> None:
    writes = [sql for sql in statements if "run_continuation" in sql.lower()]
    assert any(
        sql.lstrip().upper().startswith("INSERT INTO RUNTIME.RUN_CONTINUATION")
        and "MAX(" in sql.upper()
        and "CANONICAL_EVENT.SEQ" in sql.upper()
        for sql in writes
    ), statements
    assert not any(
        sql.lstrip().upper().startswith("SELECT MAX(") for sql in statements
    ), "max(seq) must be folded into the INSERT, not a separate SELECT"


async def test_checkpoint_folds_max_event_seq_into_insert_and_update(async_tool_database) -> None:
    factory, _context, _skill, run, identity = await running_source(async_tool_database)

    async def append_events(*sequences: int) -> None:
        async with factory() as session, session.begin():
            for seq in sequences:
                session.add(
                    CanonicalEvent(
                        tenant_id=run.tenant_id,
                        conversation_id=run.conversation_id,
                        run_id=run.id,
                        seq=seq,
                        event_type="USER_MESSAGE",
                        payload_json={"seq": seq},
                    )
                )

    await append_events(1, 2)
    with capture_sql(async_tool_database) as statements:
        await checkpoint_execution(
            factory, identity, RunnerCheckpoint(turns=1, consumed_event_seq=2)
        )
    _assert_checkpoint_insert(statements)
    async with factory() as session:
        saved = await session.scalar(
            sa.select(RunContinuation).where(RunContinuation.run_id == run.id)
        )
        assert saved is not None
        assert saved.context_upto_seq == 2 and saved.turns == 1

    await append_events(3)
    with capture_sql(async_tool_database) as statements:
        await checkpoint_execution(
            factory, identity, RunnerCheckpoint(turns=2, consumed_event_seq=2)
        )
    updates = [sql for sql in statements if "UPDATE RUNTIME.RUN_CONTINUATION" in sql.upper()]
    assert updates and "MAX(" in updates[0].upper() and "CANONICAL_EVENT.SEQ" in updates[0].upper()
    async with factory() as session:
        saved = await session.scalar(
            sa.select(RunContinuation).where(RunContinuation.run_id == run.id)
        )
        assert saved is not None
        assert saved.context_upto_seq == 3 and saved.turns == 2


async def test_checkpoint_reads_only_current_round_answers_in_one_query(
    async_tool_database: sa.ext.asyncio.AsyncEngine,
) -> None:
    factory, _, _, run, identity = await running_source(async_tool_database)

    def turn(seq: int) -> CanonicalEvent:
        return CanonicalEvent(
            tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
            seq=seq, event_type="ASSISTANT_TURN", payload_json={"tool_calls": [{"id": "reused"}]},
        )

    def answer(seq: int) -> CanonicalEvent:
        return CanonicalEvent(
            tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
            seq=seq, event_type="TOOL_CALL", payload_json={"tool_call_id": "reused"},
        )

    deleted, other_run, other_tenant = answer(4), answer(5), answer(6)
    deleted.is_deleted = True
    other_run.run_id = uuid4()
    other_tenant.tenant_id = "other"
    async with factory.begin() as session:
        session.add_all([turn(1), answer(2), turn(3), deleted, other_run, other_tenant])
    progress = RunnerCheckpoint(turns=2, tool_calls=2)
    with pytest.raises(ValueError, match="complete tool round"):
        await checkpoint_execution(factory, identity, progress)

    async with factory.begin() as session:
        session.add(answer(7))
    with capture_sql(async_tool_database) as statements:
        await checkpoint_execution(factory, identity, progress)
    reads = [sql for sql in statements if "runtime.canonical_event" in sql
             and sql.lstrip().upper().startswith(("SELECT", "WITH"))]
    assert len(reads) == 1, reads


async def test_wait_and_resume_allocate_one_range_and_write_checkpoint_once(async_tool_database) -> None:
    factory, context, skill, run, identity = await running_source(async_tool_database)
    op = await operation(factory, context, skill)
    with capture_sql(async_tool_database) as waiting:
        await try_wait(factory, identity, RunnerCheckpoint(turns=1), assistant_text="working")
    assert sum(sql.startswith("INSERT INTO runtime.run_continuation") for sql in waiting) == 1
    assert not any(sql.startswith("UPDATE runtime.run_continuation") for sql in waiting)
    assert not any("tool_result_inbox" in sql and "FOR UPDATE" in sql for sql in waiting)
    async with factory() as session:
        saved = (await session.scalars(sa.select(RunContinuation))).one()
        wait_seq = await session.scalar(sa.select(CanonicalEvent.seq).where(
            CanonicalEvent.run_id == run.id, CanonicalEvent.event_type == "RUN_WAITING_TOOL",
        ))
        assert saved.context_upto_seq == wait_seq
    await receipt(factory, run, op, {"ready": True})
    with capture_sql(async_tool_database) as resumed:
        assert await claim_continuation(factory, instance_id="next", lease_sec=30)
    for statements in (waiting, resumed):
        assert sum(sql.startswith("UPDATE runtime.conversation SET last_seq") for sql in statements) == 1


async def test_empty_inbox_checks_execution_in_one_statement(async_tool_database) -> None:
    from muad_agent_runtime.application.async_tools.materialization import materialize_results

    factory, _, _, _, identity = await running_source(async_tool_database)
    with capture_sql(async_tool_database) as statements:
        assert await materialize_results(factory, identity) == ()
    assert len(statements) == 1
    assert "policy_json" not in statements[0]
    with pytest.raises(ExecutionLeaseLost):
        await materialize_results(factory, replace(identity, epoch=identity.epoch + 1))


async def test_empty_drain_fences_execution_and_checks_cursor_in_one_statement(async_tool_database) -> None:
    factory, _, _, run, identity = await running_source(async_tool_database)
    port = DurableRuntimeEventPort(factory, identity)
    with capture_sql(async_tool_database) as statements:
        assert await port.drain_ready(0, 1) == ExecutionEventBatch((), 0)
    assert len(statements) == 1
    assert "policy_json" not in statements[0]
    for stale in (replace(identity, epoch=2), replace(identity, tenant_id="other")):
        with pytest.raises(ExecutionLeaseLost):
            await DurableRuntimeEventPort(factory, stale).drain_ready(0, 1)

    async with factory.begin() as session:
        writer = EventWriter(session)
        for kind in ("TOOL_TASK_ACCEPTED", "USER_MESSAGE", "TOOL_SUBMISSION_FAILED"):
            await writer.append(
                tenant_id=run.tenant_id, conversation_id=run.conversation_id,
                run_id=run.id, event_type=kind, payload={"kind": kind},
            )
    first = await port.drain_ready(0, 1)
    assert first.cursor == 1 and first.has_more
    assert first.messages[0].role == ModelRole.USER
    assert "TOOL_TASK_ACCEPTED" in first.messages[0].content
    last = await port.drain_ready(first.cursor, 1)
    assert last.cursor == 3 and not last.has_more
    assert "TOOL_SUBMISSION_FAILED" in last.messages[0].content
    with capture_sql(async_tool_database) as statements:
        assert await port.drain_ready(last.cursor, 1) == ExecutionEventBatch((), 3)
    assert len(statements) == 1


async def test_drain_reads_after_publish_and_preserves_full_batch_hint(async_tool_database) -> None:
    factory, context, skill, run, identity = await running_source(async_tool_database)
    port = DurableRuntimeEventPort(factory, identity)
    op = await operation(factory, context, skill)
    with capture_sql(async_tool_database) as before:
        assert await port.drain_ready(0, 1) == ExecutionEventBatch((), 0)
    assert len(before) == 1
    request = await receipt(factory, run, op, {"result": "ready"})
    with capture_sql(async_tool_database) as statements:
        batch = await port.drain_ready(0, 1)
    assert batch.has_more and len(batch.messages) == 1
    assert "BACKGROUND_RESULT" in batch.messages[0].content
    assert str(request.event_id) in batch.messages[0].content
    assert sum("tool_result_inbox" in sql and "statement_timestamp()" in sql for sql in statements) == 1
    with capture_sql(async_tool_database) as published:
        assert await port.drain_ready(0, 1) == replace(batch, has_more=False)
    assert len(published) == 2
    assert await port.drain_ready(batch.cursor, 1) == ExecutionEventBatch((), batch.cursor)


async def test_approved_dispatch_inherits_only_live_prior_writes(async_tool_database) -> None:
    from muad_agent_core.agent.termination import FailureState
    from muad_agent_runtime.application.execution_checkpoint import execution_checkpoint

    factory, _, _, run, _ = await running_source(async_tool_database)
    run.lease_owner = "original"
    previous = uuid4()
    async with factory.begin() as session:
        for owner, target, base in ((previous, "prior", 100), (run.id, "current", 200)):
            common = dict(tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=owner)
            session.add_all([
                CanonicalEvent(**common, seq=base, event_type="ASSISTANT_TURN",
                               payload_json={"tool_calls": [{"id": "call", "name": "execute"}]}),
                CanonicalEvent(**common, seq=base+1, event_type="TOOL_CALL", payload_json={
                    "tool_call_id": "call", "state": "COMPLETED", "handler_entered": False,
                    "outcome": {"error_code": "COMMAND_REVIEW_PENDING"},
                }),
                CanonicalEvent(**common, seq=base+2, event_type="TOOL_CALL_STARTED", payload_json={
                    "tool_call_id": "call", "state": "STARTED", "name": "execute",
                    "effect": "WRITE", "write_targets": [target],
                }),
            ])
    for epoch in (1, 2):
        run.execution_epoch = epoch
        with capture_sql(async_tool_database) as statements:
            checkpoint, _, _ = await execution_checkpoint(factory, run, policy_json={})
        state = FailureState.from_payload(checkpoint.failure_state)
        assert state.unknown_write_targets == ({"prior"} if epoch == 1 else {"prior", "current"})
        assert "prior" not in state.unknown_target_sources
        assert len(statements) == epoch + 1
        assert "run_continuation" in statements[0] and "canonical_event.seq" in statements[0]
        for statement in statements[1:]:
            assert "runtime.canonical_event.tenant_id = " in statement
            assert "runtime.canonical_event.conversation_id = " in statement
        history = statements[-1]
        assert "runtime.canonical_event.run_id != " in history
        assert "runtime.canonical_event.seq > " in history
        assert "GROUP BY" in history
        if epoch == 2:
            assert "runtime.canonical_event.run_id = " in statements[1]
            assert statements[1].rstrip().endswith("ORDER BY runtime.canonical_event.seq")
            assert state.unknown_target_sources["current"] == "call"
            assert checkpoint.tool_calls == 1 and checkpoint.turns == 1



@pytest.mark.parametrize("proven", [True, False])
async def test_prior_plain_text_skill_only_blocks_when_completion_is_unverified(
    async_tool_database, proven: bool,
) -> None:
    from muad_agent_core.agent.termination import FailureState
    from muad_agent_core.skill import SkillExecutionResult, SkillExecutionStatus
    from muad_agent_core.tools.outcome import tool_event_outcome
    from muad_agent_runtime.application.execution_checkpoint import execution_checkpoint
    from muad_agent_runtime.application.skill_tools import _skill_tool_result

    factory, _, _, run, identity = await running_source(async_tool_database)
    run.lease_owner = identity.owner
    run.execution_epoch = 1
    result = SkillExecutionResult(
        status=SkillExecutionStatus.SUCCEEDED, exit_code=0, stdout="report",
        execution_started=True, process_completed=proven,
    )
    outcome = _skill_tool_result(result, ()).outcome
    targets = ["skill:report", "platform:shared"]
    scope = dict(tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=uuid4())
    async with factory.begin() as session:
        session.add_all([
            CanonicalEvent(**scope, seq=1, event_type="TOOL_CALL_STARTED", payload_json={
                "tool_call_id": "c", "name": "execute", "effect": "EXTERNAL", "write_targets": targets,
            }),
            CanonicalEvent(**scope, seq=2, event_type="TOOL_CALL", payload_json={
                "tool_call_id": "c", "state": "COMPLETED", "tool_name": "execute",
                "handler_entered": True, "outcome": tool_event_outcome(outcome).model_dump(mode="json"),
            }),
        ])
    checkpoint, _, _ = await execution_checkpoint(factory, run, policy_json={})
    state = FailureState.from_payload(checkpoint.failure_state)
    assert state.unknown_write_targets == (set() if proven else set(targets))


@pytest.mark.parametrize("binding", ["valid", "wrong-task", "wrong-operation"])
async def test_handoff_requires_both_operation_and_task_bindings(async_tool_database, binding: str) -> None:
    from muad_agent_core.agent.termination import FailureState
    from muad_agent_runtime.application.execution_checkpoint import execution_checkpoint
    from muad_agent_runtime.infrastructure.models.async_tools import ToolOperation

    factory, context, skill, run, _ = await running_source(async_tool_database)
    op = await operation(factory, context, skill)
    task_id = uuid4()
    async with factory.begin() as session:
        await session.execute(
            sa.update(ToolOperation).where(ToolOperation.id == op.id).values(task_id=task_id)
        )
        common = dict(tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id)
        session.add_all([
            CanonicalEvent(**common, seq=101, event_type="ASSISTANT_TURN",
                           payload_json={"tool_calls": [{"id": "call-1", "name": "execute"}]}),
            CanonicalEvent(**common, seq=102, event_type="TOOL_CALL_STARTED", payload_json={
                "tool_call_id": "call-1", "state": "STARTED", "name": "execute",
                "effect": "WRITE", "write_targets": ["scope"], "execution_mode": "ASYNC",
            }),
            CanonicalEvent(**common, seq=103, event_type="TOOL_TASK_ACCEPTED", payload_json={
                "source_tool_call_id": "call-1",
                "task_id": str(uuid4() if binding == "wrong-task" else task_id),
                "operation_id": str(uuid4() if binding == "wrong-operation" else op.id),
            }),
        ])
    run.lease_owner = "original"
    run.execution_epoch = 2
    for original in (True, False):
        if not original:
            run.id = uuid4()
            run.execution_epoch = 1
        checkpoint, _, _ = await execution_checkpoint(factory, run, policy_json={})
        writes = FailureState.from_payload(checkpoint.failure_state).unknown_write_targets
        assert writes == (set() if binding == "valid" else {"scope"})


async def test_only_clean_first_execution_proves_prior_dispatches(async_tool_database) -> None:
    from muad_agent_runtime.application.async_tools.continuation_service import (
        ExecutionLifecycle,
        bind_execution_lifecycle,
        reset_execution_lifecycle,
    )
    from muad_agent_runtime.application.dispatch_history import VERIFIED_WRITES
    from muad_agent_runtime.application.execution_checkpoint import execution_checkpoint
    from muad_agent_runtime.application.executor import ExecutorEvent
    from muad_agent_runtime.application.run_service import _terminal_status, _track_dispatch
    from muad_contracts import RunStatus

    factory, _, _, run, identity = await running_source(async_tool_database)
    run.lease_owner = identity.owner
    token = bind_execution_lifecycle(ExecutionLifecycle())
    try:
        run.execution_epoch = 1
        with capture_sql(async_tool_database) as queries:
            await execution_checkpoint(factory, run, policy_json={})
        assert len(queries) == 1
        assert VERIFIED_WRITES not in _terminal_status(RunStatus.CANCELLED)
        _track_dispatch(ExecutorEvent("assistant.turn", {"tool_calls": [{"id": "c"}]}))
        _track_dispatch(ExecutorEvent("tool.started", {"tool_call_id": "c", "name": "write"}))
        assert VERIFIED_WRITES not in _terminal_status(RunStatus.COMPLETED)
        data = {"tool_call_id": "c", "state": "COMPLETED", "handler_entered": True,
                "tool_name": "other", "outcome": {"outcome_known": True}}
        _track_dispatch(ExecutorEvent("tool.completed", data))
        assert VERIFIED_WRITES not in _terminal_status(RunStatus.COMPLETED)
        _track_dispatch(ExecutorEvent("tool.completed", {**data, "tool_name": "write"}))
        assert _terminal_status(RunStatus.COMPLETED)[VERIFIED_WRITES] is True
        _track_dispatch(ExecutorEvent("tool.started", {"tool_call_id": "d", "name": "write"}))
        for known in (False, True):
            _track_dispatch(ExecutorEvent("tool.completed", {
                **data, "tool_name": "write", "tool_call_id": "d", "outcome": {"outcome_known": known},
            }))
        assert VERIFIED_WRITES not in _terminal_status(RunStatus.COMPLETED)
        run.execution_epoch = 2
        await execution_checkpoint(factory, run, policy_json={})
        assert VERIFIED_WRITES not in _terminal_status(RunStatus.COMPLETED)
    finally:
        reset_execution_lifecycle(token)


async def test_verified_prefix_does_not_hide_later_writes_or_cross_tenants(async_tool_database) -> None:
    from muad_agent_core.agent.termination import FailureState
    from muad_agent_runtime.application.dispatch_history import VERIFIED_WRITES
    from muad_agent_runtime.application.execution_checkpoint import execution_checkpoint
    from muad_agent_runtime.infrastructure.models.runtime import RunRecord, RunSubmission

    factory, _, _, run, identity = await running_source(async_tool_database)
    run.lease_owner = identity.owner
    owner = run.id
    scope = dict(tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=owner)
    start = {"tool_call_id": "c", "name": "write", "write_targets": ["later"]}
    async with factory.begin() as session:
        await session.execute(sa.update(RunRecord).where(RunRecord.id == owner).values(status="COMPLETED"))
        session.add(CanonicalEvent(**scope, seq=1, event_type="USER_MESSAGE", payload_json={}))
        session.add(RunSubmission(
            **scope, endpoint="create-run", first_seq=1, last_seq=1, status="CLOSED",
            actor_user_id=run.user_id, idempotency_key=uuid4().hex, request_fingerprint=uuid4().hex,
            terminal_result_json={"status": "COMPLETED", VERIFIED_WRITES: True},
        ))
    run.id, run.execution_epoch = uuid4(), 1
    with capture_sql(async_tool_database) as queries:
        await execution_checkpoint(factory, run, policy_json={})
    assert len(queries) == 1
    async with factory.begin() as session:
        session.add(CanonicalEvent(**scope, seq=2, event_type="TOOL_CALL_STARTED", payload_json=start))
        session.add(RunSubmission(
            **{**scope, "tenant_id": "foreign"}, endpoint="create-run", first_seq=1, last_seq=2,
            status="CLOSED", actor_user_id=run.user_id, idempotency_key=uuid4().hex,
            request_fingerprint=uuid4().hex, terminal_result_json={VERIFIED_WRITES: True},
        ))
    with capture_sql(async_tool_database) as queries:
        checkpoint, _, _ = await execution_checkpoint(factory, run, policy_json={})
    assert len(queries) == 2
    assert FailureState.from_payload(checkpoint.failure_state).unknown_write_targets == {"later"}


@pytest.mark.parametrize("case", ["duplicate", "wrong-name", "unknown-first", "missing-outcome"])
async def test_ambiguous_closures_cannot_release_prior_writes(async_tool_database, case: str) -> None:
    from muad_agent_core.agent.termination import FailureState
    from muad_agent_runtime.application.execution_checkpoint import execution_checkpoint

    factory, _, _, run, identity = await running_source(async_tool_database)
    run.lease_owner = identity.owner
    run.execution_epoch = 1
    scope = dict(tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=uuid4())
    calls = [{"id": "c", "name": "write"}] * (2 if case == "duplicate" else 1)
    done = {"tool_call_id": "c", "state": "COMPLETED", "handler_entered": False,
            "tool_name": "other" if case == "wrong-name" else "write"}
    async with factory.begin() as session:
        session.add_all([
            CanonicalEvent(**scope, seq=1, event_type="ASSISTANT_TURN", payload_json={"tool_calls": calls}),
            CanonicalEvent(**scope, seq=2, event_type="TOOL_CALL_STARTED", payload_json={
                "tool_call_id": "c", "name": "write", "write_targets": ["pending"],
            }),
            CanonicalEvent(**scope, seq=4, event_type="TOOL_CALL",
                           payload_json=done if case == "missing-outcome" else {**done, "outcome": {}}),
        ])
        if case == "unknown-first":
            session.add(CanonicalEvent(**scope, seq=3, event_type="TOOL_CALL", payload_json={
                **done, "handler_entered": True, "outcome": {"outcome_known": False},
            }))
    checkpoint, _, _ = await execution_checkpoint(factory, run, policy_json={})
    assert FailureState.from_payload(checkpoint.failure_state).unknown_write_targets == {"pending"}


@pytest.mark.parametrize("purpose", ["SUMMARY", "MAIN"])
async def test_attempt_read_lock_timeout_isolated_from_history(async_tool_database, purpose: str) -> None:
    from muad_agent_core.model.attempts import ModelAttempt
    from muad_agent_core.model.errors import ModelOutcomeUnknown
    from muad_agent_runtime.application.execution_checkpoint import _reconcile_model

    factory, _, _, run, _ = await running_source(async_tool_database)
    attempt = ModelAttempt(purpose=purpose)
    rows = [("MODEL_CALL_STARTED", attempt.started(uuid4(), run.deadline_at), uuid4(), 1, None)]
    async with factory.begin() as blocker, factory.begin() as session:
        await blocker.execute(sa.text("LOCK TABLE runtime.model_call_evidence IN ACCESS EXCLUSIVE MODE"))
        await session.execute(sa.text("SET LOCAL lock_timeout = '80ms'"))
        with capture_sql(async_tool_database, "model_call_evidence") as statements:
            if purpose == "SUMMARY":
                result = await _reconcile_model(session, factory, run, RunnerCheckpoint(), rows)
                assert result.skip_summary
                assert await session.scalar(sa.select(sa.literal(1))) == 1
            else:
                with pytest.raises(ModelOutcomeUnknown):
                    await _reconcile_model(session, factory, run, RunnerCheckpoint(), rows)
        assert len(statements) == 1
