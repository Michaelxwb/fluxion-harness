"""[E-20] 执行默认接入（agent / memory / artifact / locale 9 叶）。

把平台设置里 Run 用到的叶子接到既有消费点，取值一律来自**本 Run 冻结的** `policy_json`
（`agent.max_turns`/`max_tool_calls`/`max_model_retries`/`deadline_ms`、`memory.*` 5 叶、
`artifact.max_archive_files`、`locale.default_timezone`）；`artifact.retention_days` /
`cleanup_batch_size` 属 Console 清理，在**当次操作边界**从当前平台设置取（清理不是 Run）。

真实边界（业务路径不 mock）：
- **真实 PostgreSQL**：`control.platform_setting` 版本行（经真实 Console `PlatformSettingsService`
  读写）、`runtime.runtime_snapshot.policy_json` 冻结行、`runtime.user_memory` 存量记忆、
  `runtime.artifact` 清理候选；
- **真实 Runtime 装配**：Run 经真实 `RunService.start` 创建并冻结快照，执行期经真实
  `build_registry`（`MemoryToolSet` / `ArchiveToolSet` / `TimeToolSet`）与
  `DbBackedContextBuilder.load_history` 装配（模型调用不在被测范围，用 no-op 执行器替身）；
- **真实 Console 清理入口**：`muad_console_platform.cli._cleanup_artifacts`（真 CLI 命令协程）

「既有 Run/Task 行与已落库记忆不被改写」由逐列回读断言（`test_e20_..._not_rewritten`）。
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from muad_agent_core.agent import AgentRunner
from muad_agent_core.tools import ToolCall, ToolError, ToolRegistry
from muad_agent_runtime.application import (
    channel_conversations,
    channel_uploads,
    context_settings,
    run_service,
)
from muad_agent_runtime.application.async_tools.supervisor import ExecutionSupervisor
from muad_agent_runtime.application.attachments.workspace_inputs import WorkspaceInputPolicy
from muad_agent_runtime.application.context_builder import DbBackedContextBuilder
from muad_agent_runtime.application.executor import (
    AgentRunnerExecutor,
    ExecutorEvent,
    ExecutorRequest,
    RunExecutor,
    build_registry,
)
from muad_agent_runtime.application.memory_commands import MemoryWriteContext
from muad_agent_runtime.application.memory_service import MemoryService
from muad_agent_runtime.application.run_service import (
    RunService,
    adjudication_settings_of,
    execution_defaults_of,
    snapshot_policy,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    Conversation,
    RunRecord,
    RuntimeSnapshot,
    UserMemory,
)
from muad_agent_tools.runtime.archive import (
    CREATE_ARCHIVE_TOOL,
    ArchiveToolError,
)
from muad_agent_tools.runtime.memory import RECALL_TOOL, REMEMBER_TOOL
from muad_agent_tools.shared.time_tools import CURRENT_TIME_TOOL
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_artifact_store import NfsArtifactStore, SkillArtifactCache
from muad_console_platform.application.audit_service import AuditActor
from muad_console_platform.application.platform_settings_service import PlatformSettingsService
from muad_contracts.memory import RememberMemoryInput
from muad_contracts.platform_settings import (
    AgentSettings,
    ArtifactSettings,
    CompactionConfigError,
    LearningSettings,
    LocaleSettings,
    MemoryPolicySettings,
    PlatformSettings,
    PlatformSettingsError,
    PlatformSettingsSnapshot,
    TaskSettings,
    parse_platform_settings,
)

from agent_runtime.conftest import FakeResolveClient, TenantContext
from agent_runtime.test_capacity_webchat_upload_runtime_api import _seed_conversation
from agent_runtime.test_run_service import ENTRY_ID, _continuation_request, _request
from tests.kernel_adapter_contract import ScriptedModelProvider, text_reply

# ---- 被改动的 9 个叶子的目标值（刻意都不等于 schema 默认，改动才可见） ----
AGENT_OVERRIDE = AgentSettings(max_turns=7, max_tool_calls=4, deadline_ms=90_000, max_model_retries=1)
MEMORY_OVERRIDE = MemoryPolicySettings(
    write_enabled=False,
    max_injected_memories=2,
    max_injected_bytes=2048,
    max_recall_bytes=4096,
    recall_default_limit=2,
    ttl_days_user=2,
    max_entries_per_user=257,
    max_memory_bytes_per_user=131072,
    task_state_injection_enabled=False,
    consolidation_enabled=False,
)
ARTIFACT_OVERRIDE = ArtifactSettings(retention_days=5, max_archive_files=2, cleanup_batch_size=1)
LOCALE_OVERRIDE = LocaleSettings(default_locale="en-US", default_timezone="America/New_York")
TASK_OVERRIDE = TaskSettings(execution_timeout_sec=1800)
RECALL_SCENARIO = MemoryPolicySettings(
    write_enabled=True,
    max_injected_memories=2,
    max_injected_bytes=2048,
    max_recall_bytes=200,
    recall_default_limit=10,
)


# ---- 平台设置真源：真实 PG 的 control.platform_setting（经真实 Console 服务） ----


class _PgSettingsClient:
    """Runtime 的 `PlatformSettingsClient` 端口实现：直读真实 PG。

    与真实内部 HTTP 端点同一条产码路径（端点就是 `asdict(read_current().settings)`）——HTTP 客户端
    路径已由 TASK-005 的 `test_platform_settings_source.py` 覆盖，本用例只省掉那层 HTTP。
    """

    async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
        async with get_session_factory()() as session:
            snapshot = await PlatformSettingsService(session).read_current(tenant_id)
            return PlatformSettingsSnapshot(revision=snapshot.revision, settings=asdict(snapshot.settings))


async def _save_settings(tenant_id: str, **groups: Any) -> None:
    """用真实 Console `PlatformSettingsService.save` 写一版设置（真实 PG + 真实校验/审计）。"""
    async with get_session_factory()() as session:
        service = PlatformSettingsService(session)
        current = await service.read_current(tenant_id)
        settings = replace(current.settings, **groups)
        await service.save(tenant_id, AuditActor(account_id=uuid.uuid4()), current.revision, settings)
        await session.commit()


# ---- 真实 Runtime：RunService 创建 Run + 捕获执行期请求 ----


class _DrainingExecutor:
    async def run(self) -> AsyncIterator[ExecutorEvent]:
        yield ExecutorEvent(type="message.delta", data={"delta": "ok"})


class _CapturingExecutorFactory:
    """替身只替换**模型调用**这一环：`_create_run`/`_build_executor` 仍是真实代码路径。"""

    def __init__(self) -> None:
        self.requests: list[ExecutorRequest] = []

    async def __call__(self, request: ExecutorRequest) -> RunExecutor:
        self.requests.append(request)
        return _DrainingExecutor()


async def _start_run(
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    capture: _CapturingExecutorFactory,
    client: _PgSettingsClient,
) -> uuid.UUID:
    async with get_session_factory()() as session:
        service = RunService(
            session,
            fake_resolve,
            "instance-e20",
            executor_factory=capture,
            settings_client=client,
            supervisor=ExecutionSupervisor(),
        )
        started = await service.start(_request(tenant, "hello defaults"), tenant.tenant_id)
        async for _ in started.events:  # 驱动到终态：真实冻结 + 真实装配请求
            pass
        return started.run_id


async def _policy_json(run_id: uuid.UUID) -> dict[str, Any]:
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None and run.snapshot_id is not None
        snapshot = await session.get(RuntimeSnapshot, run.snapshot_id)
        assert snapshot is not None and snapshot.tenant_id == run.tenant_id
        return snapshot.policy_json


def _cache(tmp_path: Path) -> SkillArtifactCache:
    return SkillArtifactCache(NfsArtifactStore(tmp_path / "artifacts"), tmp_path / "cache")


# ---- E-20 主场景：新 Run 冻结平台设置里 Run 用到的每个叶子 ----


async def test_stale_settings_refetch_reprojects_once_per_revision(
    tenant: TenantContext, fake_resolve: FakeResolveClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    learning = LearningSettings(
        learning_enabled=True, signal_detection_enabled=False,
        retrieval_preference_items=6, verification_max_attempts=4,
    )
    await _save_settings(tenant.tenant_id, learning=learning, locale=LOCALE_OVERRIDE, agent=AGENT_OVERRIDE)
    first = await _start_run(tenant, fake_resolve, _CapturingExecutorFactory(), _PgSettingsClient())
    requests = len(fake_resolve.calls)
    transactions: list[bool] = []
    provider = ScriptedModelProvider([text_reply("ok")])
    parse = Mock(wraps=parse_platform_settings)
    for module in (run_service, context_settings, channel_conversations, channel_uploads):
        if getattr(module, "parse_platform_settings", None) is parse_platform_settings:
            monkeypatch.setattr(module, "parse_platform_settings", parse)

    class Source(_PgSettingsClient):
        async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
            transactions.append(session.in_transaction())
            if len(transactions) == 1:
                return PlatformSettingsSnapshot(revision=0, settings=asdict(PlatformSettings()))
            return await super().fetch_snapshot(tenant_id=tenant_id, trace_id=trace_id)

    async def execute(request: ExecutorRequest) -> RunExecutor:
        assert request.execution and request.execution.learning.enabled
        assert request.execution.learning.preference_items == learning.retrieval_preference_items
        runner = AgentRunner(provider=provider, registry=ToolRegistry())
        return AgentRunnerExecutor(runner=runner, request=request)

    async with get_session_factory()() as session:
        service = RunService(
            session, fake_resolve, "refresh", Source(), execute, supervisor=ExecutionSupervisor(),
        )
        message = _request(tenant, "030")
        started = await service.start(message, tenant.tenant_id)
        async for _ in started.events:
            pass
        assert (await service.start(message, tenant.tenant_id)).run_id == started.run_id
        snapshots = await session.scalars(sa.select(RunRecord.snapshot_id).where(
            RunRecord.tenant_id == tenant.tenant_id, RunRecord.id.in_([first, started.run_id]),
        ))
        original, refreshed = snapshots
        assert original == refreshed and started.run_id != first
    assert transactions == [False, False] and len(fake_resolve.calls) == requests + 2
    assert sum("learning" in call.args[0] for call in parse.call_args_list) == 2
    assert (await _policy_json(started.run_id))["learning"] == asdict(learning)
    (model,) = provider.requests
    assert "Use English (en-US)" in str(model.messages[0].content)
    assert any(item.content == message.message.text for item in model.messages)


@pytest.mark.parametrize("invalid", ["learning", "capacity", "webchat", "compaction"])
async def test_invalid_admission_settings_preserve_error_priority(
    tenant: TenantContext, fake_resolve: FakeResolveClient, invalid: str,
) -> None:
    groups = {
        "learning": {"retrieval_preference_items": -1}, "capacity": {"max_open_runs_per_user": 0},
        "webchat": {"conversation_retention_days": -1}, "compaction": {"history_budget_tokens": -1},
    }
    document: dict[str, object] = {}
    for group, values in groups.items():
        document[group] = values
        if group == invalid:
            break

    class Source:
        async def fetch_snapshot(self, *, tenant_id: str, trace_id: str = "") -> PlatformSettingsSnapshot:
            return PlatformSettingsSnapshot(revision=1, settings=document)

    conversation = await _seed_conversation(tenant, entry_id=ENTRY_ID)
    request = _continuation_request(tenant, conversation)
    async with get_session_factory()() as session:
        service = RunService(session, fake_resolve, "errors", Source(), supervisor=ExecutionSupervisor())
        if invalid in ("capacity", "webchat"):
            with pytest.raises(AppError) as caught:
                await service.start(request, tenant.tenant_id)
            assert caught.value.code == ErrorCode.PLATFORM_SETTINGS_UNAVAILABLE
            assert isinstance(caught.value.__cause__, PlatformSettingsError)
            assert invalid in str(caught.value.__cause__)
        else:
            expected = CompactionConfigError if invalid == "compaction" else PlatformSettingsError
            with pytest.raises(expected) as err:
                await service.start(request, tenant.tenant_id)
            if invalid == "learning":
                assert invalid in str(err.value)


async def test_e20_new_run_freezes_nine_execution_leaves(
    tenant: TenantContext, fake_resolve: FakeResolveClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """改叶子后新建 Run：`policy_json` 逐键冻结为新值（真实 POST 路径 + 真实 PG）。"""
    monkeypatch.setenv("SANDBOX_MODE", "bwrap")
    await _save_settings(
        tenant.tenant_id,
        agent=AGENT_OVERRIDE,
        memory=MEMORY_OVERRIDE,
        artifact=ARTIFACT_OVERRIDE,
        locale=LOCALE_OVERRIDE,
        task=TASK_OVERRIDE,
    )
    run_id = await _start_run(tenant, fake_resolve, _CapturingExecutorFactory(), _PgSettingsClient())
    policy = await _policy_json(run_id)

    assert policy["max_turns"] == AGENT_OVERRIDE.max_turns
    assert policy["max_tool_calls"] == AGENT_OVERRIDE.max_tool_calls
    assert policy["deadline_ms"] == AGENT_OVERRIDE.deadline_ms
    assert policy["max_model_retries"] == AGENT_OVERRIDE.max_model_retries
    assert policy["memory"] == asdict(MEMORY_OVERRIDE)
    assert policy["artifact"] == {
        "max_archive_files": ARTIFACT_OVERRIDE.max_archive_files,
        "workspace_inputs": WorkspaceInputPolicy().to_snapshot(),
    }
    assert execution_defaults_of(policy).workspace_inputs == WorkspaceInputPolicy()
    assert policy["locale"] == {
        "default_locale": LOCALE_OVERRIDE.default_locale,
        "default_timezone": LOCALE_OVERRIDE.default_timezone,
    }
    assert policy["task"] == {"execution_timeout_sec": TASK_OVERRIDE.execution_timeout_sec}
    # `retention_days` / `cleanup_batch_size` 属 Console 清理，**不进 Run 快照**。
    assert "retention_days" not in policy["artifact"]
    assert "cleanup_batch_size" not in policy["artifact"]


async def test_changing_console_locale_only_changes_new_run_defaults(
    tenant: TenantContext, fake_resolve: FakeResolveClient,
) -> None:
    capture = _CapturingExecutorFactory()
    client = _PgSettingsClient()
    await _save_settings(tenant.tenant_id, locale=LOCALE_OVERRIDE)
    first = await _start_run(tenant, fake_resolve, capture, client)
    await _save_settings(tenant.tenant_id, locale=replace(LOCALE_OVERRIDE, default_locale="zh-CN"))
    second = await _start_run(tenant, fake_resolve, capture, client)
    assert execution_defaults_of(await _policy_json(first)).locale == "en-US"
    assert execution_defaults_of(await _policy_json(second)).locale == "zh-CN"
    assert [req.execution.locale for req in capture.requests if req.execution] == ["en-US", "zh-CN"]
    assert all(req.freeze_reply_locale is not None for req in capture.requests)


async def test_e20_agent_policy_applies_frozen_defaults(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    """冻结的 agent 四叶经 `agent_policy_for`（真实装配）成为执行期 `AgentPolicy` 基值。"""
    from muad_agent_runtime.application.executor import agent_policy_for

    await _save_settings(tenant.tenant_id, agent=AGENT_OVERRIDE)
    capture = _CapturingExecutorFactory()
    await _start_run(tenant, fake_resolve, capture, _PgSettingsClient())

    policy = agent_policy_for(capture.requests[0])
    assert (policy.max_turns, policy.max_tool_calls) == (
        AGENT_OVERRIDE.max_turns,
        AGENT_OVERRIDE.max_tool_calls,
    )
    assert policy.deadline_ms == AGENT_OVERRIDE.deadline_ms
    assert policy.max_model_retries == AGENT_OVERRIDE.max_model_retries


async def test_e20_task_submission_freezes_execution_timeout(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    """Run 冻结的单次执行超时随异步任务提交进入 Task 快照预算（不读 Worker 环境）。"""
    from muad_agent_runtime.application.executor import _task_submission_context
    from muad_agent_runtime.application.task_client import build_task_snapshot

    await _save_settings(tenant.tenant_id, task=TASK_OVERRIDE)
    capture = _CapturingExecutorFactory()
    await _start_run(tenant, fake_resolve, capture, _PgSettingsClient())
    request = capture.requests[0]

    context = _task_submission_context(request)
    assert context is not None
    assert context.execution_timeout_sec == TASK_OVERRIDE.execution_timeout_sec
    snapshot, _ = build_task_snapshot(context, request.skills[0])
    assert snapshot["budget"]["execution_timeout_sec"] == TASK_OVERRIDE.execution_timeout_sec


async def test_e20_registry_uses_frozen_artifact_memory_and_locale(
    tenant: TenantContext, fake_resolve: FakeResolveClient, tmp_path: Path
) -> None:
    """真实 `build_registry` 用冻结值装配：归档上限、记忆写开关、时区三处行为可观测。"""
    await _save_settings(
        tenant.tenant_id,
        memory=MEMORY_OVERRIDE,
        artifact=ARTIFACT_OVERRIDE,
        locale=LOCALE_OVERRIDE,
    )
    capture = _CapturingExecutorFactory()
    await _start_run(tenant, fake_resolve, capture, _PgSettingsClient())
    request = capture.requests[0]
    assert request.run_context.submission_id is not None
    assert request.execution_identity.run_id == request.run_context.run_id
    assert request.execution_identity.tenant_id == tenant.tenant_id
    registry = build_registry(request=request, cache=_cache(tmp_path), audit_writer=None, mcp_adapter=None)

    # artifact.max_archive_files：schema 上界与执行期校验同值，且执行期真的拒收超限。
    archive = registry.get(CREATE_ARCHIVE_TOOL)
    assert archive.input_schema["properties"]["files"]["maxItems"] == ARTIFACT_OVERRIDE.max_archive_files
    with pytest.raises(ArchiveToolError) as error:
        arguments = {
            "filename": "x.zip",
            "files": [{"path": f"f{i}.txt", "content": "x"} for i in range(3)],
        }
        await archive.handler(
            arguments,
            call=ToolCall(call_id="c", name=CREATE_ARCHIVE_TOOL, arguments=arguments),
        )
    assert error.value.code == "ARCHIVE_FILES_INVALID"

    # memory.write_enabled=false ⇒ `remember` 不注册，`recall` 仍在（读侧不随写开关变化）。
    names = [definition.name for definition in registry.list()]
    assert REMEMBER_TOOL not in names
    assert RECALL_TOOL in names

    # locale.default_timezone ⇒ `current_time` 工具真的按新 IANA 时区换算。
    import json

    current_time = json.loads((
        await registry.get(CURRENT_TIME_TOOL).handler(
            {}, call=ToolCall(call_id="c", name=CURRENT_TIME_TOOL)
        )
    ).content)
    assert current_time["timezone"] == LOCALE_OVERRIDE.default_timezone
    executor = AgentRunnerExecutor(runner=None, request=request)  # type: ignore[arg-type]
    assert executor._build_run_request().reply_timezone == LOCALE_OVERRIDE.default_timezone


async def test_e20_recall_uses_frozen_limit_and_byte_cap(
    tenant: TenantContext, fake_resolve: FakeResolveClient, tmp_path: Path
) -> None:
    """`memory.recall_default_limit` 是缺省条数；`memory.max_recall_bytes` 是返回体字节上限。"""
    import json

    await _seed_memories(tenant.tenant_id, tenant.platform_user_id, count=6, value_chars=64)

    # 腿一：缺省条数与 `recall_default_limit` 同值（6 条可用、限 2 ⇒ 只回 2 条）。
    limited = replace(RECALL_SCENARIO, recall_default_limit=2, max_recall_bytes=4096)
    await _save_settings(tenant.tenant_id, memory=limited)
    capture = _CapturingExecutorFactory()
    await _start_run(tenant, fake_resolve, capture, _PgSettingsClient())
    recall = build_registry(
        request=capture.requests[0], cache=_cache(tmp_path), audit_writer=None, mcp_adapter=None
    ).get(RECALL_TOOL)
    recalled = await recall.handler({}, call=ToolCall(call_id="c", name=RECALL_TOOL))
    assert len(json.loads(recalled.content)["items"]) == 2

    # 最终 JSON 含来源/版本/TTL；装不下的条目被跳过并标 `truncated`（不静默超预算）。
    capped = replace(RECALL_SCENARIO, recall_default_limit=10, max_recall_bytes=600)
    await _save_settings(tenant.tenant_id, memory=capped)
    capture2 = _CapturingExecutorFactory()
    await _start_run(tenant, fake_resolve, capture2, _PgSettingsClient())
    recall2 = build_registry(
        request=capture2.requests[0], cache=_cache(tmp_path), audit_writer=None, mcp_adapter=None
    ).get(RECALL_TOOL)
    body = json.loads((await recall2.handler({}, call=ToolCall(call_id="c", name=RECALL_TOOL))).content)
    assert body["truncated"] is True
    assert 0 < len(body["items"]) < 6
    assert len(json.dumps(body, ensure_ascii=False).encode("utf-8")) <= 600

    # 连空封套都放不进预算：显式预算错误，不伪装成读取失败。
    tiny = replace(RECALL_SCENARIO, recall_default_limit=10, max_recall_bytes=20)
    await _save_settings(tenant.tenant_id, memory=tiny)
    capture3 = _CapturingExecutorFactory()
    await _start_run(tenant, fake_resolve, capture3, _PgSettingsClient())
    recall3 = build_registry(
        request=capture3.requests[0], cache=_cache(tmp_path), audit_writer=None, mcp_adapter=None
    ).get(RECALL_TOOL)
    with pytest.raises(ToolError) as caught:
        await recall3.handler({}, call=ToolCall(call_id="c", name=RECALL_TOOL))
    assert caught.value.code == "MEMORY_RESULT_BUDGET_EXCEEDED"


async def test_e20_memory_injection_caps_from_frozen_policy() -> None:
    """最终模型发送的独立组件使用冻结预算；权威历史只含会话事件。"""
    from muad_agent_runtime.application.memory_cache import MemoryCandidateCache
    from muad_agent_runtime.application.memory_context import MemoryContextLoader
    from muad_agent_runtime.application.memory_queries import MemoryQueries, MemoryReadScope

    tenant, conversation_id, user_id = await _seed_injection_tenant(count=5, value_chars=16)
    try:
        builder = DbBackedContextBuilder(session_factory=get_session_factory)
        loaded = await builder.load_history(
            tenant_id=tenant,
            conversation_id=conversation_id,
            user_id=user_id,
            budget_tokens=10,
        )
        assert all(message.role.value != "system" for message in loaded.messages)
        cache = MemoryCandidateCache(
            MemoryQueries(get_session_factory()),
            scope=MemoryReadScope(tenant_id=tenant, user_id=user_id),
            run_id=uuid.uuid4(),
        )
        component = await MemoryContextLoader(cache, settings=MEMORY_OVERRIDE, query="你好").refresh()
        assert len(component.references) == MEMORY_OVERRIDE.max_injected_memories
    finally:
        await _purge_tenant(tenant, conversation_id)


# ---- E-20：既有 Run/Task 行与已落库记忆不被改写 ----


async def test_e20_existing_run_and_memories_not_rewritten(
    tenant: TenantContext, fake_resolve: FakeResolveClient
) -> None:
    """配置变更只影响后续新 Run：旧 Run 的快照行逐列不动，已落库记忆一字不改。"""
    capture = _CapturingExecutorFactory()
    client = _PgSettingsClient()
    first = await _start_run(tenant, fake_resolve, capture, client)
    before = await _policy_json(first)
    assert before["max_turns"] == AgentSettings().max_turns  # 无设置行 ⇒ schema 默认

    await _seed_memories(tenant.tenant_id, tenant.platform_user_id, count=1, value_chars=8)
    memory_before = await _memory_row_snapshot(tenant.tenant_id)

    await _save_settings(tenant.tenant_id, agent=AGENT_OVERRIDE, memory=MEMORY_OVERRIDE)

    after = await _policy_json(first)
    assert after == before, "旧 Run 的 policy_json 必须逐键不动"
    assert await _memory_row_snapshot(tenant.tenant_id) == memory_before, "已落库记忆不得被改写"

    second = await _start_run(tenant, fake_resolve, _CapturingExecutorFactory(), client)
    assert (await _policy_json(second))["max_turns"] == AGENT_OVERRIDE.max_turns


# ---- E-20：真实 Console 清理入口按当前平台设置取值 ----


@pytest.fixture(autouse=True)
def _fresh_console_engine() -> AsyncIterator[None]:
    """CLI 走 Console 自己的引擎：清缓存避免跨用例复用到别的事件循环上的连接池。"""
    from muad_console_platform.infrastructure import db as console_db

    console_db.get_engine.cache_clear()
    console_db.get_session_factory.cache_clear()
    yield


async def test_e20_console_cleanup_uses_current_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`cleanup-artifacts` 的保留期与批大小默认值取自**当前**平台设置（CLI 覆盖仍优先）。

    真实 Console CLI 命令协程 + 真实 PG：`artifact.retention_days=5` 让 20 天前的产物进入候选
    （默认 30 天够不到），`artifact.cleanup_batch_size=1` 让本轮**只**清一个。
    """
    from muad_console_platform import cli as console_cli

    tenant_id = f"test-cleanup-{uuid.uuid4()}"
    root = tmp_path / "artifacts"
    old = [await _seed_artifact(root, tenant_id, age=timedelta(days=20)) for _ in range(3)]
    fresh = await _seed_artifact(root, tenant_id, age=timedelta(days=1))

    monkeypatch.setenv("ARTIFACT_ROOT", str(root))
    # retention_days=5 / cleanup_batch_size=1（都不等于 schema 默认 30 / 500）。
    await _save_settings(tenant_id, artifact=ARTIFACT_OVERRIDE)

    exit_code = await console_cli._cleanup_artifacts(
        _cleanup_args(tenant_id=tenant_id, retention_days=None, limit=None)
    )

    assert exit_code == 0
    removed = [i for i in old if not await _artifact_row_exists(i)]
    # 保留期来自设置（4 个里 3 个 20 天前的过期）；批大小来自设置（只处理 1 个）。
    assert len(removed) == ARTIFACT_OVERRIDE.cleanup_batch_size
    assert await _artifact_row_exists(fresh), "未过期的产物不得被清掉"


def _cleanup_args(*, tenant_id: str, retention_days: int | None, limit: int | None) -> Any:
    import argparse

    return argparse.Namespace(
        tenant=tenant_id,
        retention_days=retention_days,
        limit=limit,
        grace_seconds=0.0,
        dry_run=False,
    )


async def _seed_artifact(root: Path, tenant_id: str, *, age: timedelta) -> uuid.UUID:
    artifact_id = uuid.uuid4()
    key = f"cleanup/{uuid.uuid4().hex}.txt"
    path = NfsArtifactStore(root).resolve(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"bytes\n")
    stamp = (datetime.now(UTC) - age).timestamp()
    os.utime(path, (stamp, stamp))
    async with get_session_factory()() as session:
        session.add(
            Artifact(
                id=artifact_id,
                tenant_id=tenant_id,
                task_id=uuid.uuid4(),  # run_id/task_id 恰填一个（表上的 XOR 约束）
                artifact_type="OUTPUT",
                storage_key=key,
                media_type="text/plain",
                size=6,
                checksum="sha256:" + "0" * 64,
                metadata_json={},
                create_time=datetime.now(UTC) - age,
                update_time=datetime.now(UTC) - age,
            )
        )
        await session.commit()
    return artifact_id


async def _artifact_row_exists(artifact_id: uuid.UUID) -> bool:
    async with get_session_factory()() as session:
        return bool(
            await session.scalar(
                sa.select(sa.func.count()).select_from(Artifact).where(Artifact.id == artifact_id)
            )
        )


# ---- 记忆/会话种子（真实 PG） ----


async def _seed_memories(tenant_id: str, user_id: uuid.UUID, *, count: int, value_chars: int) -> None:
    context = MemoryWriteContext(
        tenant_id=tenant_id, user_id=user_id, actor_type="ADMIN", actor_id="fixture-admin"
    )
    service = MemoryService()
    for index in range(count):
        candidate = RememberMemoryInput(
            memory_kind="NOTE",
            predicate="general",
            scope_state="ABSENT",
            scope={},
            content={"text": "v" * value_chars},
            title=f"seed {index:02d}",
        ).normalized(taxonomy_version=1)
        await service.apply_candidate(
            context, candidate, command_id=uuid.uuid4().hex, endpoint="memory.admin"
        )


async def _memory_row_snapshot(tenant_id: str) -> list[tuple[Any, ...]]:
    async with get_session_factory()() as session:
        rows = (
            await session.execute(
                sa.select(
                    UserMemory.memory_key,
                    UserMemory.content_json,
                    UserMemory.version,
                    UserMemory.update_time,
                    UserMemory.enabled,
                )
                .where(UserMemory.tenant_id == tenant_id)
                .order_by(UserMemory.memory_key)
            )
        ).all()
        return [tuple(row) for row in rows]


async def _seed_injection_tenant(*, count: int, value_chars: int) -> tuple[str, uuid.UUID, uuid.UUID]:
    """种一个隔离租户：1 会话 + 一段历史 + N 条 ADMIN 记忆（真实 PG）。"""
    tenant = f"e20-{uuid.uuid4()}"
    conversation_id = uuid.uuid4()
    user_id = uuid.uuid4()
    base = datetime.now(UTC) - timedelta(days=1)
    async with get_session_factory()() as session:
        session.add(
            Conversation(
                id=conversation_id,
                tenant_id=tenant,
                user_id=user_id,
                agent_id=uuid.uuid4(),
                status="ACTIVE",
                last_seq=1,
            )
        )
        for index in range(count):
            session.add(
                UserMemory(
                    tenant_id=tenant,
                    user_id=user_id,
                    memory_key=f"inj.{index:02d}",
                    category="PREFERENCE",
                    content_json={"value": "v" * value_chars},
                    author="ADMIN",
                    enabled=True,
                    update_time=base + timedelta(minutes=index),
                )
            )
        # 历史与具名记忆组件分别加载，历史大小不再决定注入额度。
        session.add(
            CanonicalEvent(
                tenant_id=tenant,
                conversation_id=conversation_id,
                seq=1,
                event_type="USER_MESSAGE",
                payload_json={"text": "历史" * 2500},
            )
        )
        await session.commit()
    return tenant, conversation_id, user_id


async def _purge_tenant(tenant: str, conversation_id: uuid.UUID) -> None:
    async with get_session_factory()() as session:
        for model in (UserMemory, CanonicalEvent, Conversation):
            await session.execute(model.__table__.delete().where(model.tenant_id == tenant))
        await session.commit()
    assert conversation_id  # 会话随之删除；参数保留以表明清理范围


def test_old_policy_without_default_locale_returns_none() -> None:
    """旧 policy 只冻结了 timezone：不臆造语言，留给调用方省略语言段。"""
    policy = snapshot_policy()
    policy["locale"] = {"default_timezone": "America/New_York"}

    defaults = execution_defaults_of(policy)

    assert defaults.locale is None
    assert defaults.timezone == "America/New_York"


# ---- C-02 Run 侧：审核开关随 Run 冻结，经 `_build_executor` 读到执行器请求 ----


async def test_c02_new_run_freezes_adjudication_and_forwards_to_executor(
    tenant: TenantContext, fake_resolve: FakeResolveClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """审核开关随 Run 冻结进 `policy_json`，再由 `_build_executor` 读到 `ExecutorRequest`。

    回归锚点：执行器曾误从 `RunRecord.policy_json`（该属性不存在）取冻结段而整条装配崩。
    真实 `RunService.start` + 真实 PG；只替身模型调用那一环。
    """
    from muad_agent_core.adjudication.settings import (
        AdjudicationMode,
        AdjudicationSettings,
        OnUnavailable,
    )

    monkeypatch.setenv("MUAD_ADJUDICATION_MODE", "OBSERVE")
    monkeypatch.setenv("MUAD_ADJUDICATION_ON_UNAVAILABLE", "FAIL_OPEN")

    capture = _CapturingExecutorFactory()
    run_id = await _start_run(tenant, fake_resolve, capture, _PgSettingsClient())
    policy = await _policy_json(run_id)

    expected = AdjudicationSettings.from_env()
    assert expected.mode is AdjudicationMode.OBSERVE
    assert expected.on_unavailable is OnUnavailable.FAIL_OPEN
    assert policy["adjudication"] == expected.frozen_payload()
    assert policy["adjudication"]["schema_version"] == 2
    assert "enabled" not in policy["adjudication"]
    # 冻结段经真实 `_build_executor` 传到执行器请求（非再读环境变量）。
    request = capture.requests[0]
    assert request.adjudication is not None
    assert request.adjudication.mode is AdjudicationMode.OBSERVE
    assert request.adjudication.on_unavailable is OnUnavailable.FAIL_OPEN


def test_adjudication_settings_of_parses_frozen_section() -> None:
    """有冻结段：按段解析（含后端形态、so 路径与域档位）。"""
    from muad_agent_core.adjudication.settings import (
        AdjudicationBackendKind,
        AdjudicationMode,
        DomainMode,
        OnUnavailable,
    )

    settings = adjudication_settings_of(
        {
            "adjudication": {
                "schema_version": 2,
                "adjudication_mode": "OBSERVE",
                "on_unavailable": "REQUIRE_HUMAN",
                "mode_skill": "HIGH_RISK_ONLY",
                "mode_task": "OFF",
                "adjudication_backend": "so",
                "adjudication_so_path": "/opt/libmuad_adjudicate.so",
            }
        }
    )
    assert settings is not None
    assert settings.mode is AdjudicationMode.OBSERVE
    assert settings.on_unavailable is OnUnavailable.REQUIRE_HUMAN
    assert settings.effective_mode("skill") is DomainMode.HIGH_RISK_ONLY
    assert settings.effective_mode("task") is DomainMode.OFF
    assert settings.backend is AdjudicationBackendKind.SO
    assert settings.so_path == "/opt/libmuad_adjudicate.so"


@pytest.mark.parametrize(
    "policy",
    [None, {}, {"adjudication": None}, {"adjudication": {}}],
)
def test_adjudication_settings_of_absent_section_returns_none(policy: Any) -> None:
    """无冻结段（本需求上线前的旧 Run / 未开审核）⇒ None，执行器边界回退 from_env。"""
    assert adjudication_settings_of(policy) is None
