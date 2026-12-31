"""B-22 and B-12 auxiliary: real settings, snapshots, owned reads and tool history."""

import json
from dataclasses import asdict, replace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from muad_agent_core.tools import ToolCall
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.attachments.workspace_inputs import WorkspaceInputPolicy
from muad_agent_runtime.application.context_builder import DbBackedContextBuilder
from muad_agent_runtime.application.executor import build_registry
from muad_agent_runtime.application.memory_queries import MemoryQueries, MemoryReadScope
from muad_agent_runtime.application.run_service import RunService, execution_defaults_of, snapshot_policy
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    MemoryConsolidationJob,
)
from muad_agent_tools.runtime.memory import FORGET_TOOL
from muad_console_platform.application.platform_settings_service import (
    MemoryQuotaReductionRequiresMaintenance,
)
from muad_contracts import ResolveDefinitionResponse
from muad_contracts.platform_settings import (
    LearningSettings,
    MemoryPolicySettings,
    PlatformSettingsError,
    default_compaction_settings,
)

from agent_runtime.conftest import FakeResolveClient, TenantContext
from tests.agent_runtime.memory_redesign_write_support import context, seed_facts
from tests.agent_runtime.test_execution_defaults_settings import (
    _cache,
    _CapturingExecutorFactory,
    _PgSettingsClient,
    _policy_json,
    _save_settings,
    _start_run,
)
from tests.agent_runtime.test_run_service import (
    _continuation_request,
    _seed_waiting_run_with_snapshot,
)

pytestmark = pytest.mark.integration


async def test_b22_memory_redesign_old_run_reads_250_and_forgets_after_quota_increase(
    tenant,
    fake_resolve,
    tmp_path,
):
    capture, client = _CapturingExecutorFactory(), _PgSettingsClient()
    old = await _start_run(tenant, fake_resolve, capture, client)
    before = await _policy_json(old)
    await _save_settings(tenant.tenant_id, memory=MemoryPolicySettings(max_entries_per_user=300))
    new = await _start_run(tenant, fake_resolve, _CapturingExecutorFactory(), client)
    assert (await _policy_json(new))["memory"]["max_entries_per_user"] == 300
    assert (await _policy_json(old)) == before
    ctx = context(tenant=tenant.tenant_id, user=tenant.platform_user_id)
    await seed_facts(get_engine(), ctx, 250)
    queries = MemoryQueries(get_session_factory())
    scope = MemoryReadScope(tenant_id=ctx.tenant_id, user_id=ctx.user_id)
    assert len((await queries.read_snapshot(scope)).legacy_rows) == 250
    registry = build_registry(
        request=capture.requests[0], cache=_cache(tmp_path), audit_writer=None, mcp_adapter=None
    )
    async with get_engine().connect() as connection:
        memory_id = (
            await connection.execute(
                sa.text(
                    "SELECT id FROM runtime.user_memory"
                    " WHERE tenant_id=:t AND user_id=:u AND memory_key='seed.1'"
                ),
                {"t": ctx.tenant_id, "u": ctx.user_id},
            )
        ).scalar_one()
    arguments = {"memory_id": str(memory_id), "expected_version": 1}
    result = json.loads(
        (
            await registry.get(FORGET_TOOL).handler(
                arguments,
                call=ToolCall(
                    call_id="old-run-forget",
                    name=FORGET_TOOL,
                    arguments=arguments,
                ),
            )
        ).content
    )
    assert result["deleted"] and result["version"] == 2
    assert len((await queries.read_snapshot(scope)).legacy_rows) == 249
    with pytest.raises(MemoryQuotaReductionRequiresMaintenance):
        await _save_settings(tenant.tenant_id, memory=MemoryPolicySettings(max_entries_per_user=200))
    assert await _policy_json(old) == before


@pytest.mark.parametrize("leaf,value", [("ttl_days_user", 2), ("consolidation_timeout_sec", 20)])
async def test_b12_single_memory_leaf_changes_only_new_run_and_job_uses_source_snapshot(
    tenant,
    fake_resolve,
    leaf,
    value,
):
    client = _PgSettingsClient()
    old = await _start_run(tenant, fake_resolve, _CapturingExecutorFactory(), client)
    before = await _policy_json(old)
    async with get_session_factory().begin() as session:
        from muad_agent_runtime.infrastructure.models.runtime import RunRecord

        run = await session.get(RunRecord, old)
        job = await session.scalar(
            sa.select(MemoryConsolidationJob).where(
                MemoryConsolidationJob.tenant_id == tenant.tenant_id, MemoryConsolidationJob.run_id == old
            )
        )
        assert job is not None and job.snapshot_id == run.snapshot_id and job.status == "PENDING"
    await _save_settings(tenant.tenant_id, memory=replace(MemoryPolicySettings(), **{leaf: value}))
    new = await _start_run(tenant, fake_resolve, _CapturingExecutorFactory(), client)
    after = await _policy_json(new)
    expected = {**before, "memory": {**before["memory"], leaf: value}}
    assert after == expected and await _policy_json(job.run_id) == before
    assert asdict(execution_defaults_of(before).memory_policy) == before["memory"]
    assert before["deadline_ms"] == after["deadline_ms"]
    from muad_agent_runtime.application.memory_jobs import MemoryJobs

    owners = MemoryJobs(get_session_factory())
    async with get_session_factory()() as session:
        others = await session.scalars(
            sa.select(MemoryConsolidationJob.id).where(MemoryConsolidationJob.id != job.id)
        )
    claim = await owners.claim("frozen-old-job", exclude=frozenset(others))
    assert claim is not None and claim.id == job.id
    fixed = await owners.freeze_input(claim, credential_canaries=())
    assert fixed["through_seq"] == job.through_seq and fixed["input_scope_revision"] == 0
    assert await _policy_json(job.run_id) == before


@pytest.mark.parametrize("missing", ["ttl_days_user", "consolidation_timeout_sec", "max_entries_per_user"])
def test_frozen_memory_snapshot_cannot_silently_fill_a_missing_policy_leaf(missing):
    policy = snapshot_policy()
    del policy["memory"][missing]
    with pytest.raises(PlatformSettingsError):
        execution_defaults_of(policy)


@pytest.mark.parametrize("budget_tokens", [1, 128, 100_000])
async def test_frozen_history_budget_preserves_whole_tool_rounds(
    async_tool_database, budget_tokens
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    tenant, conversation, user = "frozen-tool-history", uuid4(), uuid4()
    async with factory.begin() as session:
        session.add(Conversation(id=conversation, tenant_id=tenant, user_id=user, agent_id=uuid4()))
        _seed_tool_rounds(session, tenant, conversation, rounds=30)
    loaded = await DbBackedContextBuilder(session_factory=lambda: factory).load_history(
        tenant_id=tenant,
        conversation_id=conversation,
        user_id=user,
        budget_tokens=budget_tokens,
    )

    messages = loaded.messages
    declared = {
        call.id for message in messages for call in message.tool_calls
    }
    returned = {message.tool_call_id for message in messages if message.tool_call_id}
    assert returned, "预算再小也必须读到最近的完整工具回合"
    assert returned <= declared, "工具结果不得先于声明它的 assistant 消息出现"
    assert declared <= returned, "被读取的 assistant 工具调用必须带齐它的结果"


def _seed_tool_rounds(session, tenant, conversation, *, rounds=8):
    for index in range(rounds):
        call_id = f"call-{index}"
        session.add_all(
            [
                CanonicalEvent(
                    tenant_id=tenant,
                    conversation_id=conversation,
                    seq=index * 2 + 1,
                    event_type="ASSISTANT_TURN",
                    payload_json={"tool_calls": [{"id": call_id, "name": "probe", "arguments": {}}]},
                ),
                CanonicalEvent(
                    tenant_id=tenant,
                    conversation_id=conversation,
                    seq=index * 2 + 2,
                    event_type="TOOL_CALL",
                    payload_json={"tool_call_id": call_id, "tool_name": "probe", "preview": "ok"},
                ),
            ]
        )


@pytest.mark.parametrize("sandbox_mode", ["bwrap", "dev-unsafe"])
async def test_b12_only_history_budget_leaf_changes_new_run_while_continuation_keeps_frozen_policy(
    tenant: TenantContext, resolved: ResolveDefinitionResponse, fake_resolve: FakeResolveClient,
    monkeypatch: pytest.MonkeyPatch, sandbox_mode: str,
) -> None:
    """等待中的 Run 由普通消息续接：历史预算读冻结值，新 Run 才读新设置。"""
    monkeypatch.setenv("SANDBOX_MODE", sandbox_mode)
    conversation, old = await _seed_waiting_run_with_snapshot(tenant, resolved)
    before = await _policy_json(old)
    assert "workspace_inputs" not in before["artifact"]
    async with get_session_factory().begin() as session:
        row = await session.get(Conversation, conversation)
        assert row is not None
        row.last_seq = 16
        _seed_tool_rounds(session, tenant.tenant_id, conversation)
    await _save_settings(
        tenant.tenant_id,
        compaction=replace(default_compaction_settings(), history_budget_tokens=1024),
    )
    capture, supervisor = _CapturingExecutorFactory(), ExecutionSupervisor()
    try:
        async with get_session_factory()() as session:
            started = await RunService(
                session, fake_resolve, "frozen-resume",
                settings_client=_PgSettingsClient(),
                executor_factory=capture,
                supervisor=supervisor,
            ).start(
                _continuation_request(tenant, conversation, "回答预算验证"),
                tenant.tenant_id,
                idempotency_key=uuid4().hex,
            )
            assert started.resumed
            events = [event async for event in started.events]
    finally:
        await supervisor.close()
    assert capture.requests, events
    assert await _policy_json(old) == before
    new = await _start_run(tenant, fake_resolve, _CapturingExecutorFactory(), _PgSettingsClient())
    artifact = dict(before["artifact"])
    if sandbox_mode == "bwrap":
        artifact["workspace_inputs"] = WorkspaceInputPolicy().to_snapshot()
    assert (await _policy_json(new)) == {
        **before,
        "artifact": artifact,
        "compaction": {**before["compaction"], "history_budget_tokens": 1024},
        # 直构的旧快照没有成员信息，新 Run 冻结该模型的空成员列表。
        "model_members": [],
        "learning": asdict(LearningSettings()),
    }
