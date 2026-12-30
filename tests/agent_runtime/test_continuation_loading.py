"""Segment-local reads with a real snapshot, event stream and attachment store."""

import asyncio
from inspect import isawaitable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.context.plan import ContextPlan
from muad_agent_core.model import ModelMessage, ModelRole
from muad_agent_runtime.application.async_tools.continuation_service import ExecutionIdentity
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.attachments.inbound import INBOUND_DOCUMENT
from muad_agent_runtime.application.context_builder import LoadedHistory
from muad_agent_runtime.application.context_settings import compaction_settings_of
from muad_agent_runtime.application.continuation_execution import (
    _ContinuationInputs,
    _prepare_continuation,
)
from muad_agent_runtime.application.executor import (
    ExecutorRequest,
    ExecutorRunContext,
    ModelAttemptLedger,
    PooledModelProvider,
    _context_compactor,
    _summary_provider_for,
)
from muad_agent_runtime.application.run_service import (
    RunService,
    _parallel_reads,
    build_snapshot,
    read_segment_start,
)
from muad_agent_runtime.application.task_client import TaskSubmissionContext
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.model_config_reader import MemberRef
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    ModelCallEvidence,
    RunRecord,
    RunSubmission,
)
from muad_agent_runtime.infrastructure.runtime_snapshot_store import RuntimeSnapshotStore
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import ResolveDefinitionResponse
from muad_contracts.model_control import cap_key_resource_key
from muad_contracts.platform_settings import CompactionSettings, NullPlatformSettingsClient, SummarySettings
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.conftest import FakeResolveClient
from agent_runtime.model_control_support import ready_control, redis_client, seed_member, seed_model
from tests.async_tool_continuations import running_source

pytestmark = pytest.mark.integration


class _Credentials:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.requested: list[str] = []
        self.wait_for = asyncio.Event()
        self.wait_for.set()
        self.summary_id: UUID | None = None
        self.summary_payload: dict[str, Any] = {}
        self.stopped = asyncio.Event()
        self.fail_primary = False

    async def resolve_credentials(
        self,
        *,
        tenant_id: str,
        payload: dict[str, Any],
        trace_id: str = "",
    ) -> dict[str, Any]:
        assert not self.session.in_transaction()
        self.requested.append(payload["model_id"])
        if payload["model_id"] == str(self.summary_id):
            self.summary_payload = payload
            self.wait_for.set()
            if self.fail_primary:
                try:
                    await asyncio.Event().wait()
                finally:
                    self.stopped.set()
            raise OSError("summary service unavailable")
        await self.wait_for.wait()
        return {} if self.fail_primary else {"model": {"api_key": f"test-{len(self.requested)}"}}


def _service(session: AsyncSession, resolve: FakeResolveClient, credentials: _Credentials) -> RunService:
    return RunService(
        session,
        resolve,
        "local",
        NullPlatformSettingsClient(),
        supervisor=ExecutionSupervisor(),
        credentials_client=credentials,
    )


def _event(run: RunRecord, submission: UUID, seq: int, kind: str, **payload: object) -> CanonicalEvent:
    return CanonicalEvent(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        submission_id=submission,
        seq=seq,
        event_type=kind,
        payload_json=payload,
    )


async def _seed_input(run: RunRecord, submission: UUID) -> None:
    async with get_session_factory().begin() as session:
        session.add(
            RunSubmission(
                id=submission,
                tenant_id=run.tenant_id,
                run_id=run.id,
                conversation_id=run.conversation_id,
                idempotency_key=str(submission),
                endpoint="runs",
                request_fingerprint="test",
                actor_user_id=run.user_id,
            )
        )
        await session.flush()
        session.add(_event(run, submission, 1, "RUN_CREATED", resumed=False))
        session.add(_event(run, submission, 2, "USER_MESSAGE", text="before wait"))


async def test_latest_submission_first_start_and_current_input_share_one_read() -> None:
    _, _, _, run, _ = await running_source(get_engine())
    original, latest = uuid4(), uuid4()
    await _seed_input(run, original)
    statements: list[str] = []

    def capture(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
        if "runtime.run_submission" in sql or "runtime.canonical_event" in sql:
            statements.append(sql)

    async with get_session_factory()() as session:
        sa.event.listen(get_engine().sync_engine, "before_cursor_execute", capture)
        try:
            key, event, payload = await read_segment_start(session, run)
        finally:
            sa.event.remove(get_engine().sync_engine, "before_cursor_execute", capture)
        assert len(statements) == 1
        assert key == original and event is not None
        assert event.seq == 1 and event.data == {"resumed": False}
        assert event.timestamp is not None
        assert payload == {"text": "before wait"}
        session.add(RunSubmission(
            id=latest, tenant_id=run.tenant_id, run_id=run.id, conversation_id=run.conversation_id,
            idempotency_key=str(latest), endpoint="runs", request_fingerprint="next",
            actor_user_id=run.user_id,
        ))
        await session.flush()
        deleted = _event(run, latest, 3, "RUN_CREATED", resumed=True)
        deleted.is_deleted = True
        session.add(deleted)
        await session.flush()
        key, event, payload = await read_segment_start(session, run)
        assert key == latest and event is None and payload is None
        # 复核使用驱动返回的 UUID，类型推断可能与 Python 构造的 UUID 不同。
        assert await read_segment_start(session, run, key) == (latest, None, None)
        session.add(_event(run, latest, 4, "USER_MESSAGE", text="new submission"))
        await session.flush()
        assert await read_segment_start(session, run) == (latest, None, {"text": "new submission"})
        session.add(_event(run, latest, 5, "RUN_CREATED", resumed=True))
        session.add(_event(run, latest, 6, "RUN_CREATED", resumed=False))
        session.add(_event(run, original, 7, "USER_MESSAGE", text="older submission"))
        await session.flush()
        key, event, payload = await read_segment_start(session, run)
        assert key == latest and event is not None and event.seq == 5
        assert event.data == {"resumed": True}
        assert payload == {"text": "new submission"}
        old_key, old_event, skipped = await read_segment_start(session, run, original)
        assert old_key == original and old_event is not None and old_event.seq == 1
        assert skipped is None


async def test_current_input_uses_latest_live_message_and_wait_within_run_and_tenant() -> None:
    _, _, _, run, _ = await running_source(get_engine())
    submission = uuid4()
    await _seed_input(run, submission)
    async with get_session_factory()() as session:
        session.add(_event(run, submission, 3, "RUN_WAITING_TOOL"))
        session.add(_event(run, submission, 4, "USER_MESSAGE", text="first"))
        session.add(_event(run, submission, 5, "USER_MESSAGE", text="latest", message_id="m5"))
        deleted = _event(run, submission, 6, "USER_MESSAGE", text="deleted")
        deleted.is_deleted = True
        session.add(deleted)
        for seq, kind in ((7, "USER_MESSAGE"), (9, "RUN_WAITING_TOOL")):
            foreign = _event(run, submission, seq, kind)
            foreign.tenant_id = "other-tenant"
            unrelated = _event(run, submission, seq + 1, kind)
            unrelated.run_id = uuid4()
            session.add_all((foreign, unrelated))
        await session.flush()
        _, _, payload = await read_segment_start(session, run)
        assert payload == {"text": "latest", "message_id": "m5"}
        session.add(_event(run, submission, 11, "RUN_WAITING_TOOL"))
        await session.flush()
        assert (await read_segment_start(session, run))[2] is None


async def test_corrupt_start_keeps_submission_for_failure_settlement(
    fake_resolve: FakeResolveClient,
) -> None:
    _, _, _, run, _ = await running_source(get_engine())
    submission = uuid4()
    await _seed_input(run, submission)
    async with get_session_factory().begin() as session:
        await session.execute(
            sa.update(CanonicalEvent)
            .where(
                CanonicalEvent.tenant_id == run.tenant_id,
                CanonicalEvent.run_id == run.id,
                CanonicalEvent.event_type == "RUN_CREATED",
            )
            .values(payload_json=["invalid"])
        )
    async with get_session_factory()() as session:
        service = _service(session, fake_resolve, _Credentials(session))
        key, event, payload = await read_segment_start(session, run)
        assert key == submission and event is None and payload == {"text": "before wait"}
        with pytest.raises(ValueError, match="RUN_CREATED payload"):
            await service._start_segment_event(run, submission, True)


async def test_plain_input_shares_the_snapshot_connection_and_credentials_refresh_next_segment(
    fake_resolve: FakeResolveClient,
) -> None:
    _, context, skill, run, _ = await running_source(get_engine())
    submission = uuid4()
    await _seed_input(run, submission)
    async with get_session_factory()() as session:
        client = _Credentials(session)
        service = _service(session, fake_resolve, client)
        checkouts = 0

        def checkout(*_args: object) -> None:
            nonlocal checkouts
            checkouts += 1

        sa.event.listen(get_engine().sync_engine, "checkout", checkout)
        try:
            _, _, payload = await read_segment_start(session, run)
            first = await _prepare_continuation(service, run, payload)
        finally:
            sa.event.remove(get_engine().sync_engine, "checkout", checkout)
        assert checkouts == 1
        assert (first.current_text, first.current_attachments) == ("before wait", ())
        assert first.model.api_key == "test-1"
        assert (await service._start_segment_event(run, submission, True)).data["resumed"] is False
        async with get_session_factory().begin() as writer:
            writer.add(_event(run, submission, 3, "RUN_WAITING_TOOL"))
        _, _, payload = await read_segment_start(session, run)
        assert payload is None
        second = await _prepare_continuation(service, run, payload)
        assert (second.current_text, second.current_attachments) == ("", ())
        assert second.model.api_key == "test-2"
        assert second.skills == first.skills == (skill,)
        assert client.requested == [str(context.model.id)] * 2
        assert not fake_resolve.calls


async def _seed_attachments(run: RunRecord, submission: UUID) -> list[UUID]:
    current, previous, deleted, foreign = uuid4(), uuid4(), uuid4(), uuid4()
    async with get_session_factory().begin() as session:
        for key in (current, previous, deleted, foreign, uuid4()):
            session.add(
                Artifact(
                    id=key,
                    run_id=run.id,
                    tenant_id="other-tenant" if key == foreign else run.tenant_id,
                    conversation_id=run.conversation_id,
                    artifact_type=INBOUND_DOCUMENT,
                    storage_key=str(key),
                    media_type="text/plain",
                    size=1,
                    checksum="a" * 64,
                    metadata_json={"kind": "DOCUMENT"},
                    is_deleted=key == deleted,
                )
            )
        session.add(_event(run, submission, 3, "RUN_WAITING_TOOL"))
        session.add(
            _event(
                run,
                submission,
                4,
                "USER_MESSAGE",
                text="after wait",
                attachments=[
                    {"artifact_id": str(key)} for key in (deleted, previous, foreign, uuid4(), current)
                ],
            )
        )
        removed = _event(run, submission, 5, "RUN_WAITING_TOOL")
        removed.is_deleted = True
        session.add(removed)
    return [previous, current]


async def test_credentials_overlap_live_attachment_check(fake_resolve: FakeResolveClient) -> None:
    _, _, _, run, _ = await running_source(get_engine())
    submission = uuid4()
    await _seed_input(run, submission)
    current = await _seed_attachments(run, submission)
    async with get_session_factory()() as session:
        client = _Credentials(session)
        service = _service(session, fake_resolve, client)
        _, _, payload = await read_segment_start(session, run)
        client.wait_for.clear()
        reads: list[str] = []

        def capture(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
            if "FROM runtime.artifact" in sql:
                assert client.requested and not session.in_transaction()
                reads.append(sql)
                client.wait_for.set()

        sa.event.listen(get_engine().sync_engine, "before_cursor_execute", capture)
        try:
            async with asyncio.timeout(5):
                inputs = await _prepare_continuation(service, run, payload)
        finally:
            sa.event.remove(get_engine().sync_engine, "before_cursor_execute", capture)
        assert len(reads) == 1
        assert inputs.current_text.startswith("after wait\n") and inputs.model.api_key == "test-1"
        assert "第 1、3、4 个附件不可用" in inputs.current_text
        assert [item.artifact_id for item in inputs.current_attachments] == current


@pytest.mark.parametrize("fail_primary", [False, True])
async def test_independent_summary_credentials_and_primary_failure_cleanup(
    fake_resolve: FakeResolveClient,
    fail_primary: bool,
) -> None:
    model = fake_resolve.response.model
    async with get_session_factory()() as session:
        client = _Credentials(session)
        service = _service(session, fake_resolve, client)
        client.wait_for.clear()
        client.summary_id = uuid4()
        client.fail_primary = fail_primary
        request = service._runtime_credentials(
            uuid4(),
            "tenant",
            uuid4(),
            model,
            (),
            summary_model=model.model_copy(update={"id": client.summary_id}),
        )
        async with asyncio.timeout(5):
            if fail_primary:
                with pytest.raises(AppError) as error:
                    await request
                assert error.value.code == ErrorCode.CREDENTIAL_MISSING
                assert client.stopped.is_set()
            else:
                primary, summary, _ = await request
                assert primary.api_key and summary is None
        assert set(client.requested) == {str(model.id), str(client.summary_id)}


async def _with_summary(
    context: TaskSubmissionContext, summary_id: UUID, members: tuple[MemberRef, ...] | None
) -> RunRecord:
    summary = context.model.model_copy(
        update={"id": summary_id, "model_id": "summary", "params": {"max_tokens": 64}}
    )
    snapshot = build_snapshot(
        tenant_id=context.tenant_id,
        resolved=ResolveDefinitionResponse(
            agent=context.agent, model=context.model, skills=list(context.skills)
        ),
        compaction=CompactionSettings(summary=SummarySettings(enabled=True, model_ref=str(summary_id))),
        summary_model=summary,
        summary_members=members,
    )
    async with get_session_factory().begin() as session:
        run = await session.scalar(
            sa.select(RunRecord).where(
                RunRecord.tenant_id == context.tenant_id, RunRecord.id == context.source_run_id
            )
        )
        assert run is not None
        run.snapshot_id = (await RuntimeSnapshotStore(session).insert_shared(snapshot)).id
    return run


@pytest.mark.parametrize("mode", ["direct", "missing", "untimed", "empty"])
async def test_continuation_summary_direct_credentials_and_empty_pool(
    fake_resolve: FakeResolveClient, mode: str
) -> None:
    _, context, _, _, _ = await running_source(get_engine())
    summary_id = uuid4()
    members = (MemberRef(uuid4(), uuid4(), 1),) if mode == "untimed" else None
    run = await _with_summary(context, summary_id, () if mode == "empty" else members)
    if mode == "untimed":
        run.deadline_at = None
    async with get_session_factory()() as session:
        client = _Credentials(session)
        if mode == "missing":
            client.summary_id = summary_id
        inputs = await _prepare_continuation(_service(session, fake_resolve, client), run, None)
        assert inputs.model.api_key
        if mode == "empty":
            assert inputs.summary_members == () and client.requested == [str(context.model.id)]
            assert inputs.summary is not None and inputs.summary.api_key is None
            return
        assert sorted(client.requested) == sorted([str(context.model.id), str(summary_id)])
        if mode == "missing":
            assert inputs.summary is None
        else:
            assert inputs.summary is not None and inputs.summary.api_key


async def _compact_with_pool(
    run: RunRecord, inputs: _ContinuationInputs, client: _Credentials, root: Path
) -> ContextPlan:
    request = ExecutorRequest(
        agent=inputs.agent,
        model=inputs.model,
        input_text="",
        is_cancel_requested=lambda: asyncio.sleep(0, result=False),
        run_context=ExecutorRunContext(run.tenant_id, run.id, run.conversation_id, run.user_id),
        execution_identity=ExecutionIdentity.of(run),
        deadline_at=run.deadline_at,
        credentials_client=client,
        pool=inputs.pool,
        summary_model=inputs.summary,
        summary_model_members=inputs.summary_members,
        compaction=compaction_settings_of(inputs.policy),
    )
    provider, owned = await _summary_provider_for(
        request, audit_writer=None, timeout_sec=1, transport=None, ledger=ModelAttemptLedger()
    )
    assert isinstance(provider, PooledModelProvider) and owned is None
    compactor = _context_compactor(request, provider, pooled=True, artifact_root=str(root))
    assert compactor is not None
    old = ModelMessage(role=ModelRole.USER, content="original", source_event_seq=1)
    plan = ContextPlan(
        prefix=(), pinned=(), older=((old,),), working=(), material_end_seq=1, earlier_records=1
    )
    return await compactor.compact_plan(plan)


async def test_continuation_resolves_only_selected_summary_and_releases_on_transport_error(
    fake_resolve: FakeResolveClient, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _, context, _, _, _ = await running_source(get_engine())
    tenant = context.tenant_id
    summary_id = await seed_model(tenant)
    seed = await seed_member(tenant, summary_id)
    await ready_control(tenant)
    members = (MemberRef(seed.deployment_id, seed.credential_id, 1),)
    run = await _with_summary(context, summary_id, members)
    async with get_session_factory()() as session:
        client = _Credentials(session)
        client.summary_id = summary_id
        inputs = await _prepare_continuation(_service(session, fake_resolve, client), run, None)
        assert inputs.summary is not None and inputs.summary.api_key is None
        assert inputs.summary_members == members and inputs.model.api_key
        assert client.requested == [str(context.model.id)]
        compacted = await _compact_with_pool(run, inputs, client, tmp_path)
        assert compacted.covered_seq == 0
        assert any(message.content == "original" for message in compacted.all_messages())
        assert any(record.msg == "context_summary_call_failed" for record in caplog.records)
        assert client.requested == [str(context.model.id), str(summary_id)]
        payload = client.summary_payload
        assert payload["execution_ref"] == {"type": "RUN", "id": str(run.id)}
        assert payload["deployment_id"] == str(seed.deployment_id)
        assert payload["credential_id"] == str(seed.credential_id)
        assert payload["expected_revision"] == 1
        query = sa.select(ModelCallEvidence).where(
            ModelCallEvidence.tenant_id == tenant, ModelCallEvidence.owner_id == run.id
        )
        evidence = (await session.scalars(query)).one()
        assert (evidence.workload, evidence.state, evidence.outcome) == ("BACKGROUND", "SETTLED", "NOT_SENT")
        async with await redis_client() as redis:
            inflight = redis.hget(cap_key_resource_key(tenant, seed.key_resource_id), "inflight")
            assert isawaitable(inflight) and await inflight == "0"


async def test_same_model_and_empty_history_reuse_only_within_segment(
    fake_resolve: FakeResolveClient,
) -> None:
    _, context, _, run, _ = await running_source(get_engine())
    model = context.model
    async with get_session_factory()() as session:
        client = _Credentials(session)
        service = _service(session, fake_resolve, client)
        primary, summary, _ = await service._runtime_credentials(
            run.id,
            run.tenant_id,
            run.user_id,
            model,
            (),
            summary_model=model,
        )
        assert summary is not None and primary.api_key == summary.api_key == "test-1"
        assert client.requested == [str(model.id)]
        history = LoadedHistory(covered_seq=10)
        run.execution_epoch = 1
        assert await service._restored_history(run, history, RunnerCheckpoint(), None, ()) is history
        run.execution_epoch = 2
        assert await service._restored_history(run, history, RunnerCheckpoint(), None, ()) is not history


async def test_cancelling_segment_drains_both_reads() -> None:
    entered = asyncio.Barrier(3)
    closed: set[str] = set()

    async def read(name: str) -> None:
        try:
            await entered.wait()
            await asyncio.Event().wait()
        finally:
            closed.add(name)

    async with asyncio.timeout(5):
        task = asyncio.create_task(_parallel_reads(read("credentials"), read("input")))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed == {"credentials", "input"}
