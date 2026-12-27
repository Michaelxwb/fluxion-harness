"""[B-113/B-117/S-06/E-06] 执行链审计与 Artifact 外置（真实 PostgreSQL + 文件系统）。"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from muad_agent_core.agent import AgentRunner
from muad_agent_core.model import (
    ModelRateLimitedError,
    ModelRequest,
    ModelRequestError,
    ModelResponse,
)
from muad_agent_core.model.attempts import ModelAttempt
from muad_agent_core.model.errors import ProviderRateLimited
from muad_agent_core.tools import (
    ToolCall,
    ToolDefinition,
    ToolEffect,
    ToolExecutionPipeline,
    ToolRegistry,
    ToolResult,
)
from muad_agent_core.tools.pipeline import RunnableToolCall
from muad_agent_runtime.api.deps import get_executor_factory
from muad_agent_runtime.application.attachments.tool_results import ArtifactResultWriter
from muad_agent_runtime.application.executor import (
    MAX_INLINE_RESULT_BYTES,
    AgentRunnerExecutor,
    AuditedModelProvider,
    ExecutorRequest,
    ExecutorRunContext,
    RunExecutor,
    ToolCallRecorder,
    _preview_args,
)
from muad_agent_runtime.application.model_call_trace import ModelCallTrace
from muad_agent_runtime.infrastructure.audit_writer import RuntimeAuditWriter
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    ModelInvocationAudit,
    ToolCallAudit,
)
from muad_agent_runtime.main import app
from muad_contracts import ResolvedAgent, ResolvedModel
from muad_contracts.platform_settings import ToolResultSettings

from agent_runtime.conftest import FakeExecutor, TenantContext, parse_sse

#: 稳定入口身份：同一测试的多条消息必须落在同一条会话上（入口是会话作用域的一部分）。
ENTRY_ID = uuid.uuid4()

#: 外置阈值只从 schema 取（TASK-011 收敛：源码里不再有第二套默认常量）。
TOOL_RESULT_ARTIFACT_BYTES = ToolResultSettings().persist_threshold_bytes

TENANT = f"exec-{uuid.uuid4()}"
RUN_ID = uuid.uuid4()
CONV_ID = uuid.uuid4()
USER_ID = uuid.uuid4()


def _writer() -> RuntimeAuditWriter:
    return RuntimeAuditWriter(
        tenant_id=TENANT,
        run_id=RUN_ID,
        task_id=None,
        conversation_id=CONV_ID,
        user_id=USER_ID,
        session_factory=get_session_factory,
    )


@pytest.fixture(autouse=True)
async def _cleanup() -> AsyncIterator[None]:
    yield
    async with get_session_factory()() as session:
        for model in (ToolCallAudit, ModelInvocationAudit, Artifact):
            await session.execute(model.__table__.delete().where(model.tenant_id == TENANT))
        await session.commit()


async def _close_round(recorder: ToolCallRecorder, *, call_id: str, content: str) -> str:
    """回合收口（design ADR-04）：整批判定、落盘与审计行都在这一步发生。

    逐条调用只做缓冲，所以直连 recorder 的用例必须自己收口 —— 生产里这一步由 `AgentRunner`
    在回合末调用（`finish_round`），不收口等于在测一个永远等不到回合结束的中间态。
    """
    results = await recorder.finish_round(
        (ToolResult(content=content, call_id=call_id),)
    )
    return results[0].content


async def test_tool_recorder_audits_and_externalizes_large_result(tmp_path) -> None:
    """[B-113] 工具执行落 tool_call_audit；大结果外置 Artifact 并返回引用。"""
    recorder = ToolCallRecorder(
        context=ExecutorRunContext(
            tenant_id=TENANT, run_id=RUN_ID, conversation_id=CONV_ID, user_id=USER_ID
        ),
        audit_writer=_writer(),
        artifact_writer=ArtifactResultWriter(tmp_path),
    )
    definition = ToolDefinition(
        name="demo_tool",
        description="d",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
    )
    large = "x" * (9 * 1024)

    async def handler(arguments: Any, *, call: ToolCall) -> ToolResult:
        return ToolResult(large)

    result = await recorder(
        definition,
        {"q": "x"},
        handler=handler,
        call=ToolCall(call_id="call-demo-1", name=definition.name),
    )
    content = await _close_round(recorder, call_id="call-demo-1", content=result.content)
    payload = json.loads(content)
    assert payload["artifact"]["size"] == len(large)
    assert payload["artifact"]["preview"].startswith("x")

    async with get_session_factory()() as session:
        audits = (
            await session.execute(
                sa.select(ToolCallAudit).where(ToolCallAudit.tenant_id == TENANT)
            )
        ).scalars().all()
        assert len(audits) == 1
        assert audits[0].tool_call_id == "call-demo-1"  # 必须是模型给的调用 id，不是工具名
        assert audits[0].tool_name == "demo_tool"
        # `_tool_kind` 现状口径：非 `mcp::` 前缀一律归 SKILL
        assert audits[0].tool_kind == "SKILL"
        assert audits[0].status == "OK"
        assert audits[0].artifact_id is not None

        artifacts = (
            await session.execute(
                sa.select(Artifact).where(Artifact.tenant_id == TENANT)
            )
        ).scalars().all()
        assert len(artifacts) == 1
        assert artifacts[0].artifact_type == "TOOL_RESULT"
        assert (tmp_path / artifacts[0].storage_key).is_file()


async def test_content_delivery_tool_result_is_not_externalized(tmp_path) -> None:
    """[回归 2026-10-01] 声明 `externalizable_result=False` 的「内容投递」工具，结果不得外置。

    事故现场：`load_skill` 返回 8320 字节（> 8KB 外置阈值）被换成 `{"artifact": {...}}` 与
    400 字符预览，模型只看到正文的 1/20，**且没有任何报错**。而当时的
    `test_tool_recorder_audits_and_externalizes_large_result` 恰好借用 `load_skill` 当夹具名
    并断言它**被外置** —— 测试在为正相反的行为背书，这才是规则冲突没被发现的原因。
    """
    recorder = ToolCallRecorder(
        context=ExecutorRunContext(
            tenant_id=TENANT, run_id=RUN_ID, conversation_id=CONV_ID, user_id=USER_ID
        ),
        audit_writer=_writer(),
        artifact_writer=ArtifactResultWriter(tmp_path),
    )
    definition = ToolDefinition(
        name="demo_tool",
        description="d",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
        externalizable_result=False,
    )
    large = "x" * (TOOL_RESULT_ARTIFACT_BYTES + 256)  # 前置条件：确实超过通用外置阈值

    async def handler(arguments: Any, *, call: ToolCall) -> ToolResult:
        return ToolResult(large)

    result = await recorder(
        definition,
        {"q": "x"},
        handler=handler,
        call=ToolCall(call_id="call-inline-1", name=definition.name),
    )
    content = await _close_round(recorder, call_id="call-inline-1", content=result.content)

    assert content == large
    assert "artifact" not in content

    async with get_session_factory()() as session:
        artifact_count = await session.scalar(
            sa.select(sa.func.count()).select_from(Artifact).where(Artifact.tenant_id == TENANT)
        )
        assert artifact_count == 0
        audit = (
            await session.execute(
                sa.select(ToolCallAudit).where(ToolCallAudit.tenant_id == TENANT)
            )
        ).scalar_one()
        assert audit.artifact_id is None


async def test_content_delivery_tool_result_is_externalized_above_inline_cap(tmp_path) -> None:
    """「不可外置」不等于「无限直通」：超过内联上限仍然外置。

    没有这道兜底，一个超大 SKILL.md 会直接打爆上下文 —— 而唯一拦着它的就是这条上限。
    它同时把「渐进式披露」从建议变成约束：正文放 SKILL.md，大段规范放 references/。
    """
    recorder = ToolCallRecorder(
        context=ExecutorRunContext(
            tenant_id=TENANT, run_id=RUN_ID, conversation_id=CONV_ID, user_id=USER_ID
        ),
        audit_writer=_writer(),
        artifact_writer=ArtifactResultWriter(tmp_path),
    )
    definition = ToolDefinition(
        name="demo_tool",
        description="d",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
        externalizable_result=False,
    )
    huge = "x" * (MAX_INLINE_RESULT_BYTES + 1)

    async def handler(arguments: Any, *, call: ToolCall) -> ToolResult:
        return ToolResult(huge)

    result = await recorder(
        definition,
        {"q": "x"},
        handler=handler,
        call=ToolCall(call_id="call-inline-2", name=definition.name),
    )
    content = await _close_round(recorder, call_id="call-inline-2", content=result.content)

    payload = json.loads(content)
    assert payload["artifact"]["size"] == len(huge)


async def test_tool_recorder_audits_failure_status() -> None:
    recorder = ToolCallRecorder(
        context=ExecutorRunContext(
            tenant_id=TENANT, run_id=RUN_ID, conversation_id=CONV_ID, user_id=USER_ID
        ),
        audit_writer=_writer(),
        artifact_writer=None,
    )
    definition = ToolDefinition(
        name="mcp::demo::search",
        description="d",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
    )

    async def handler(arguments: Any, *, call: ToolCall) -> ToolResult:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await recorder(
        definition,
        {"q": "x"},
        handler=handler,
        call=ToolCall(call_id="call-demo-2", name=definition.name),
    )
    # 生产里失败会被 runner 转成一条 tool 消息继续走回合（`tool_failure_content`），
    # 所以收口时拿到的就是这个形态的工具消息。
    await _close_round(recorder, call_id="call-demo-2", content="tool failed: RuntimeError: boom")

    async with get_session_factory()() as session:
        audit = (
            await session.execute(
                sa.select(ToolCallAudit).where(ToolCallAudit.tenant_id == TENANT)
            )
        ).scalar_one()
        assert audit.tool_kind == "MCP"
        assert audit.status == "ERROR"
        assert audit.error_code == "COMMON_INTERNAL_ERROR"


async def test_tool_recorder_accepts_retry_of_same_prepared_call() -> None:
    recorder = ToolCallRecorder(
        context=ExecutorRunContext(
            tenant_id=TENANT, run_id=RUN_ID, conversation_id=CONV_ID, user_id=USER_ID
        ),
        audit_writer=_writer(),
        artifact_writer=None,
    )
    attempts = 0

    async def handler(arguments: Any, *, call: ToolCall) -> ToolResult:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("first transport attempt failed")
        return ToolResult("recovered")

    registry = ToolRegistry()
    registry.register(ToolDefinition("lookup", "lookup", {"type": "object"}, ToolEffect.READ, handler))
    pipeline = ToolExecutionPipeline(registry=registry, audit=recorder)
    prepared = await pipeline.prepare_execution(
        pipeline.prepare(call_id="same-call", tool_name="lookup", arguments={"query": "example"})
    )
    assert isinstance(prepared, RunnableToolCall)
    with pytest.raises(RuntimeError, match="first transport attempt failed"):
        await pipeline.run_prepared(prepared)
    completed = await pipeline.run_prepared(prepared)
    results = await recorder.finish_round((completed.result,))
    assert results[0].content == "recovered"

    async with get_session_factory()() as session:
        audit = (
            await session.scalars(sa.select(ToolCallAudit).where(ToolCallAudit.tenant_id == TENANT))
        ).one()
        assert audit.tool_call_id == "same-call"
        assert audit.status == "OK"
        assert audit.args_preview_json == {"query": "example"}


async def test_coded_tool_error_is_recorded_with_its_own_code(tenant: TenantContext) -> None:
    """工具自己的错误码必须落进 `tool_call_audit`，而不是被兜底成 `COMMON_INTERNAL_ERROR`。

    各工具的错误类型（`AttachmentToolError`/`ArchiveToolError`/`SkillToolError`…）**都带
    `.code`**，此前只有 `AppError` 被识别，其余全落兜底 —— 于是「附件不存在」「ZIP 超限」与
    「运行时真炸了」在审计里一模一样，按错误码做的统计没有意义（2026-10-03 review）。
    """

    class CodedToolError(RuntimeError):
        def __init__(self, code: str, message: str) -> None:
            self.code = code
            self.message = message
            super().__init__(message)

    recorder = ToolCallRecorder(
        context=ExecutorRunContext(
            tenant_id=TENANT, run_id=RUN_ID, conversation_id=CONV_ID, user_id=USER_ID
        ),
        audit_writer=_writer(),
        artifact_writer=None,
    )
    definition = ToolDefinition(
        name="read_attachment",
        description="d",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
    )

    async def handler(arguments: Any, *, call: ToolCall) -> ToolResult:
        raise CodedToolError("ATTACHMENT_NOT_FOUND", "附件不存在或不可访问")

    with pytest.raises(CodedToolError):
        await recorder(
        definition,
        {"artifact_id": "x"},
        handler=handler,
        call=ToolCall(call_id="call-coded", name=definition.name),
    )
    await _close_round(
        recorder, call_id="call-coded", content="tool failed: CodedToolError"
    )

    async with get_session_factory()() as session:
        audit = (
            await session.execute(
                sa.select(ToolCallAudit).where(ToolCallAudit.tenant_id == TENANT)
            )
        ).scalar_one()
        assert audit.status == "ERROR"
        assert audit.error_code == "ATTACHMENT_NOT_FOUND"


class _FlakyProvider:
    def __init__(self, failures: int) -> None:
        self._failures = failures
        self.calls = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        if self.calls <= self._failures:
            raise ProviderRateLimited("limited", retry_after=0.0)
        return ModelResponse(content="ok", finish_reason="stop")


class _RejectingProvider:
    """400 语义：归一化成 MODEL_UNAVAILABLE 前必须留下可诊断的安全原因。"""

    async def complete(self, request: ModelRequest) -> ModelResponse:
        raise ModelRequestError(
            "model request rejected: 400 (type=invalid_request_error, param=messages)"
        )


async def test_model_events_link_each_retry_to_its_exact_audit_row() -> None:
    """Real runner/executor and PostgreSQL audit writer; retry IDs must not alias another attempt."""
    trace = ModelCallTrace()
    provider = AuditedModelProvider(_FlakyProvider(failures=1), _writer(), model="test", model_trace=trace)
    runner = AgentRunner(provider=provider, registry=ToolRegistry())

    async def not_cancelled() -> bool:
        return False

    request = ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="test", revision=1, instructions="", runtime_config={}),
        model=ResolvedModel(
            id=uuid.uuid4(),
            model_id="test",
            revision=1,
            protocol="OPENAI",
            base_url="http://localhost",
            params={},
        ),
        input_text="question",
        is_cancel_requested=not_cancelled,
    )
    events = [
        event async for event in AgentRunnerExecutor(runner=runner, request=request, model_trace=trace).run()
    ]
    calls = [event for event in events if event.type.startswith("model.")]
    assert [event.type for event in calls] == [
        "model.started",
        "model.completed",
        "model.started",
        "model.completed",
    ]
    ids = [event.data["model_audit_id"] for event in calls]
    assert [event.data["call_attempt_id"] for event in calls] == ids
    assert len({event.data["logical_call_id"] for event in calls}) == 1
    assert [event.data["attempt_no"] for event in calls] == [1, 1, 2, 2]
    assert ids[0] == ids[1] and ids[2] == ids[3] and ids[0] != ids[2]
    async with get_session_factory()() as session:
        rows = (
            (
                await session.execute(
                    sa.select(ModelInvocationAudit).where(ModelInvocationAudit.tenant_id == TENANT)
                )
            )
            .scalars()
            .all()
        )
    audits = {str(row.id): row for row in rows}
    assert set(audits) == {ids[0], ids[2]}
    assert audits[ids[0]].status == "RETRY" and audits[ids[2]].status == "OK"


async def test_audited_model_provider_records_each_attempt() -> None:
    """[S-06/E-06] 逐 attempt 审计：失败 RETRY + 成功 OK，attempt 递增。"""
    provider = AuditedModelProvider(
        _FlakyProvider(failures=2), _writer(), model="gpt-4o-mini"
    )
    request = ModelRequest(
        model_id="gpt-4o-mini", messages=(), tools=(), temperature=None, max_tokens=None, params={}
    )
    logical = request.attempt.logical_call_id
    for ordinal in (1, 2):
        with pytest.raises(ModelRateLimitedError):
            await provider.complete(replace(request, attempt=ModelAttempt(logical, ordinal)))
    response = await provider.complete(replace(request, attempt=ModelAttempt(logical, 3)))
    assert response.content == "ok"

    async with get_session_factory()() as session:
        rows = (
            await session.execute(
                sa.select(ModelInvocationAudit)
                .where(ModelInvocationAudit.tenant_id == TENANT)
                .order_by(ModelInvocationAudit.attempt)
            )
        ).scalars().all()
        assert [(row.attempt, row.status) for row in rows] == [
            (0, "RETRY"),
            (1, "RETRY"),
            (2, "OK"),
        ]
        assert rows[0].retry_reason == "RATE_LIMITED"
        assert rows[-1].error_code is None


async def test_request_rejection_is_logged_with_safe_reason_before_normalization(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """上游 4xx 归一化成 MODEL_UNAVAILABLE 前，日志必须留下 status/type/param 级原因。"""
    provider = AuditedModelProvider(
        _RejectingProvider(), _writer(), model="deepseek-flash", provider="openai-compatible"
    )
    request = ModelRequest(
        model_id="deepseek-flash",
        messages=(),
        tools=(),
        temperature=None,
        max_tokens=None,
        params={},
    )
    with caplog.at_level(
        logging.WARNING, logger="muad_agent_runtime.application.executor"
    ):
        with pytest.raises(ModelRequestError):
            await provider.complete(request)

    record = next(item for item in caplog.records if item.message == "model_request_rejected")
    assert record.provider == "openai-compatible" and record.model == "deepseek-flash"
    assert "400" in record.reason
    assert "invalid_request_error" in record.reason and "param=messages" in record.reason

    async with get_session_factory()() as session:
        row = (
            await session.execute(
                sa.select(ModelInvocationAudit).where(ModelInvocationAudit.tenant_id == TENANT)
            )
        ).scalar_one()
        assert row.status == "ERROR" and row.error_code == "COMMON_INTERNAL_ERROR"


async def test_run_request_carries_history_and_credentials_surface(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    """执行请求携带上下文历史与内存凭据；历史含前序 USER/ASSISTANT 轮次。"""
    seen: list[ExecutorRequest] = []

    async def factory(request: ExecutorRequest) -> RunExecutor:
        seen.append(request)
        return FakeExecutor(request)

    app.dependency_overrides[get_executor_factory] = lambda: factory
    payload = {
        "agent_id": str(tenant.agent_id),
        "platform_user_id": str(tenant.platform_user_id),
        "channel": {"type": "WECOM", "entry_id": str(ENTRY_ID), "bot_id": "bot-1"},
        "message": {"id": f"msg-{uuid.uuid4()}", "type": "text", "text": "first"},
    }
    first = await client.post("/v1/runs", json=payload, headers={"X-Tenant-Id": tenant.tenant_id})
    assert first.status_code == 200
    first_events = parse_sse(first.text)
    assert first_events[-1]["type"] == "run.completed", first.text
    assert first_events[-1]["data"]["status"] == "COMPLETED", first.text
    conversation_id = first_events[0]["data"]["conversation_id"]

    second = await client.post(
        "/v1/runs",
        json={
            **payload,
            "conversation_id": conversation_id,
            "message": {"id": f"msg-{uuid.uuid4()}", "type": "text", "text": "second"},
        },
        headers={"X-Tenant-Id": tenant.tenant_id},
    )
    assert second.status_code == 200

    history = seen[-1].history
    contents = [message.content for message in history]
    assert contents[0] == "first"
    assert "runtime execution engine" in " ".join(contents)  # 第一轮 assistant 回复
    assert contents[-1] == "second"
    assert seen[-1].run_context is not None
    assert seen[-1].run_context.tenant_id == tenant.tenant_id


async def test_tool_recorder_keeps_repeated_same_tool_calls_distinct() -> None:
    """同一工具在一次 Run 内被调用多次：每次都须落一行，且 tool_call_id 各不相同。

    回归（2026-10-01 排查）：此前用**工具名**充当 `tool_call_id`，而
    `runtime.tool_call_audit` 上有 `UNIQUE (run_id, tool_call_id)`（`0002` 迁移）
    ⇒ 同名工具第二次调用必定撞唯一约束。又因审计曾与工具执行写在同一条 `finally` 里，异常还会把工具
    本身的成功结果一并掩盖 —— 真实表现是模型第二次 `load_skill` 直接失败、
    skill 整个用不了（此前用例只断言 `tool_name`，所以从未触发）。
    """
    recorder = ToolCallRecorder(
        context=ExecutorRunContext(
            tenant_id=TENANT, run_id=RUN_ID, conversation_id=CONV_ID, user_id=USER_ID
        ),
        audit_writer=_writer(),
        artifact_writer=None,
    )
    definition = ToolDefinition(
        name="load_skill",
        description="d",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
    )

    async def handler(arguments: Any, *, call: ToolCall) -> ToolResult:
        return ToolResult(f"ok:{arguments['skill_key']}")

    first = await recorder(
        definition,
        {"skill_key": "a"},
        handler=handler,
        call=ToolCall(call_id="call-a", name=definition.name),
    )
    second = await recorder(
        definition,
        {"skill_key": "b"},
        handler=handler,
        call=ToolCall(call_id="call-b", name=definition.name),
    )
    assert (first.content, second.content) == ("ok:a", "ok:b")
    # 同一个回合里的两次调用**一起**收口：整批判定看的就是"本轮全部结果"
    results = await recorder.finish_round(
        (
            ToolResult(content=first.content, call_id="call-a"),
            ToolResult(content=second.content, call_id="call-b"),
        )
    )
    assert [result.content for result in results] == ["ok:a", "ok:b"]

    async with get_session_factory()() as session:
        rows = (
            (
                await session.execute(
                    sa.select(ToolCallAudit)
                    .where(ToolCallAudit.tenant_id == TENANT)
                    .order_by(ToolCallAudit.create_time)
                )
            )
            .scalars()
            .all()
        )
    assert [row.tool_call_id for row in rows] == ["call-a", "call-b"]
    assert {row.tool_name for row in rows} == {"load_skill"}
    assert {row.status for row in rows} == {"OK"}


def test_tool_args_preview_is_redacted_before_it_reaches_the_audit_table() -> None:
    """入参预览落 `runtime.tool_call_audit` 之前**必须过脱敏**。

    预览装的是**模型自己写的内容**：`write_artifact(content=...)`、
    `create_archive(files=[{content: ...}])` 都会把正文开头塞进来。模型完全可能在文件里写一段
    带 `api_key=…`/`token=…` 的配置，而那 200 字符会直接落进审计表——`RULE-secret-001`
    要求密钥不得进入日志与审计。这里复用**同一套** `muad_logging.redaction` 策略。

    同时断言**非敏感内容不受影响**：脱敏只该改它认得的键值对，不该顺手改动正文。
    """
    preview = _preview_args(
        {
            "content": "配置如下：\napi_key=sk-live-abcdef123456\n其余正文照旧",
            "filename": "notes.md",
        }
    )

    assert "sk-live-abcdef123456" not in preview["content"], "密钥落进了审计预览"
    assert "***" in preview["content"], "脱敏没有生效"
    assert "其余正文照旧" in preview["content"], "非敏感正文不得被改动"
    assert preview["filename"] == "notes.md", "不含敏感键的值不得被改动"


def test_tool_args_preview_strips_nul_before_it_reaches_the_audit_table() -> None:
    """入参预览落库前必须清掉 NUL 字节。

    `runtime.tool_call_audit` 的文本/JSONB 列不接受 `\\x00`：命令参数里一旦带 NUL
    （如模型去读 `/proc/*/cmdline`、拼二进制片段），INSERT 会抛
    `CharacterNotInRepertoireError: invalid byte sequence ... 0x00` 并让整个 Run 失败。
    见 docs/bugs/2026-11-27-run-common-internal-error-nul-audit.md。
    """
    preview = _preview_args(
        {
            "command": "cat /proc/3193/cmdline\x00\x00python\x00-u\x00",
            "target": "workspace",
        }
    )

    assert "\x00" not in preview["command"], "NUL 字节落进了审计预览，写库会失败"
    assert "cat /proc/3193/cmdline" in preview["command"], "非 NUL 内容不得被改动"
    assert preview["target"] == "workspace", "不含 NUL 的值不得被改动"


class _RecordingAuditWriter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def record_tool_call(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


@pytest.mark.unit
async def test_safe_record_audit_delegates_to_writer() -> None:
    """回归：`_safe_record_audit` 必须调 writer，而不是递归调用自己。

    曾写成 `await self._safe_record_audit(**kwargs)`：RecursionError 被吞、只留 warning，
    导致 `tool_call_audit` 一行都不落库。
    """
    recorder = object.__new__(ToolCallRecorder)
    writer = _RecordingAuditWriter()
    recorder._audit = writer  # type: ignore[attr-defined]

    await recorder._safe_record_audit(tool_call_id="call-1", status="OK")

    assert writer.calls == [{"tool_call_id": "call-1", "status": "OK"}]


@pytest.mark.unit
async def test_safe_record_audit_swallows_writer_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """审计写失败只告警，不影响工具执行结果。"""

    class _BoomWriter:
        async def record_tool_call(self, **kwargs: Any) -> None:
            raise RuntimeError("audit db down")

    recorder = object.__new__(ToolCallRecorder)
    recorder._audit = _BoomWriter()  # type: ignore[attr-defined]

    with caplog.at_level(logging.WARNING):
        await recorder._safe_record_audit(tool_call_id="call-2")

    assert "tool call audit write failed" in caplog.text


def _mcp_request(enabled: bool) -> object:
    from types import SimpleNamespace

    from muad_agent_core.adjudication.settings import AdjudicationMode, AdjudicationSettings

    return SimpleNamespace(
        adjudication=AdjudicationSettings(
            mode=AdjudicationMode.ENFORCE if enabled else AdjudicationMode.OFF
        ),
        skills=[],
        effective_risk=None,
        run_context=None,
        mcp_servers=[],
        credentials=SimpleNamespace(mcp_secrets={}),
        checkpoint=None,
        unattended=False,
    )


@pytest.mark.unit
def test_mcp_adjudication_missing_adjudicator_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """审核已启用但无 adapter/servers：行为不变（返回 base），但必须打 WARN。"""
    from muad_agent_runtime.application import executor as executor_module

    monkeypatch.setattr(
        executor_module, "_frozen_tool_policy", lambda request, **_kw: (lambda call: None)
    )
    with caplog.at_level(logging.WARNING):
        result = executor_module._adjudication_policy(
            _mcp_request(enabled=True), registry=None, mcp_adapter=None  # type: ignore[arg-type]
        )
    assert callable(result)
    assert "adjudication is inactive" in caplog.text


@pytest.mark.unit
def test_mcp_adjudication_disabled_does_not_warn(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """审核总开关关闭时不打 WARN（避免误报）。"""
    from muad_agent_runtime.application import executor as executor_module

    monkeypatch.setattr(
        executor_module, "_frozen_tool_policy", lambda request, **_kw: (lambda call: None)
    )
    with caplog.at_level(logging.WARNING):
        executor_module._adjudication_policy(
            _mcp_request(enabled=False), registry=None, mcp_adapter=None  # type: ignore[arg-type]
        )
    assert "adjudication is inactive" not in caplog.text


@pytest.mark.integration
async def test_adjudication_columns_persist_into_tool_call_audit() -> None:
    """F-02：审核三列（decision/ref/final_hash）与 diagnostic 真实落库，不是只过内存。"""
    from datetime import datetime

    await _writer().record_tool_call(
        tool_call_id="call-adj-1",
        tool_name="execute",
        tool_kind="SKILL",
        prepared_args_hash="sha256:abc",
        args_preview_json={"command": "rm -rf /"},
        status="OK",
        start_time=datetime.now(UTC),
        adjudication_decision="block",
        adjudicator_ref="so:libmuad_adjudicate.so@abc123456789",
        final_command_hash="sha256:deadbeef",
        diagnostic_json={"adjudication": {"mode": "ENFORCE", "reason": "danger"}},
    )

    async with get_session_factory()() as session:
        row = await session.scalar(
            sa.select(ToolCallAudit).where(
                ToolCallAudit.tenant_id == TENANT,
                ToolCallAudit.tool_call_id == "call-adj-1",
            )
        )
        assert row is not None
        assert row.adjudication_decision == "block"
        assert row.adjudicator_ref == "so:libmuad_adjudicate.so@abc123456789"
        assert row.final_command_hash == "sha256:deadbeef"
        assert row.diagnostic_json["adjudication"]["mode"] == "ENFORCE"


async def test_tool_audit_and_externalized_result_share_one_transaction(tmp_path) -> None:
    recorder = ToolCallRecorder(
        context=ExecutorRunContext(
            tenant_id=TENANT, run_id=RUN_ID, conversation_id=CONV_ID, user_id=USER_ID
        ),
        audit_writer=_writer(),
        artifact_writer=ArtifactResultWriter(tmp_path),
    )
    definition = ToolDefinition(
        name="demo_tool_tx",
        description="d",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
    )
    large = "x" * (9 * 1024)

    async def handler(arguments: Any, *, call: ToolCall) -> ToolResult:
        del arguments, call
        return ToolResult(large)

    result = await recorder(
        definition,
        {"q": "x"},
        handler=handler,
        call=ToolCall(call_id="call-tx-1", name=definition.name),
    )
    async with get_session_factory()() as session:
        engine = session.bind.sync_engine
    commits: list[str] = []

    def capture(_conn):
        commits.append("commit")

    sa.event.listen(engine, "commit", capture)
    try:
        await _close_round(recorder, call_id="call-tx-1", content=result.content)
    finally:
        sa.event.remove(engine, "commit", capture)
    assert len(commits) == 1, "外置产物与工具审计必须同事务一次提交"
    async with get_session_factory()() as session:
        audit = (
            await session.execute(
                sa.select(ToolCallAudit).where(ToolCallAudit.tenant_id == TENANT)
            )
        ).scalar_one()
        artifact = (
            await session.execute(
                sa.select(Artifact).where(Artifact.tenant_id == TENANT)
            )
        ).scalar_one()
    assert audit.artifact_id == artifact.id
