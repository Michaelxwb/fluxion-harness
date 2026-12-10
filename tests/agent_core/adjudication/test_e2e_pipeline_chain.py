"""端到端集成：真实执行器链路（pipeline → policy → MCP 后端 → 裁决 → 审计）一次跑通。

这里不逐组件测，而是把**真实**的 `ToolExecutionPipeline`、`AdjudicationPolicy`、
`find_role`、`McpAdjudicationBackend`、`McpServerDefinition` catalog、以及审计契约
（`build_audit`/`command_hash`）串成一条链，只把最外层 MCP 网络调用（`execute_tool_result`）
换成桩——真实网络不在单测里跑。验证 core 事实：

- allow：pipeline 真正调用 handler，返回 SUCCEEDED，审计记 allow；
- block：pipeline 返回 POLICY_DENIED，handler 不跑，审计记 block + 受控 reason；
- review：pipeline 在 prepare 阶段抛 `ReviewSignal`（ReviewRequired 子类）并透传给上层，
  携带 command_id 与送审的同一份冻结命令；
- unavailable：adapter 抛异常 → fail-closed，返回 POLICY_DENIED + COMMAND_ADJUDICATOR_UNAVAILABLE；
- OBSERVE：放行但审计记"未审核放行"，handler 跑；
- 替换后端形态（函数内联形态）上层 pipeline 行为零改动一致；
- 审跑一致：审计 `final_command_hash` 恒等于 sha256(下发文本)，伪造不一致必抛。

为了让"谁审"来自配置而非代码，server catalog 用真实 `McpServerDefinition` + `capabilities`
声明，`find_role` 在测试里定位审核官——不硬编码 server key/工具名。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

import pytest
from muad_agent_core.tools import (
    PreparedToolCall,
    ReviewRequired,
    RunnableToolCall,
    ToolDefinition,
    ToolEffect,
    ToolExecutionPipeline,
    ToolRegistry,
    ToolResult,
    build_prepared_call,
)
from muad_agent_runtime.application.adjudication import (
    COMMAND_ADJUDICATOR,
    COMMAND_ADJUDICATOR_UNAVAILABLE,
    COMMAND_BLOCKED,
    AdjudicationMode,
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationSettings,
    AdjudicationVerdict,
    AuditConsistencyError,
    McpAdjudicationBackend,
    OnUnavailable,
    ReviewSignal,
    build_audit,
    command_hash,
    find_role,
    verify_command_hash,
)
from muad_agent_runtime.application.mcp_runtime_adapter import (
    McpServerDefinition,
    McpToolDefinition,
)
from muad_contracts.tool_runtime import ToolRetrySafety

#: 判官工具返回的脚本化裁决（按测试改写）。
_RESPONSE: dict[str, Any] = {"data": {"decision": "allow", "reason": ""}}


@dataclass
class _McpResult:
    text: str


class _ScriptedAdapter:
    """桩掉最外层 MCP 网络调用；记录实际发给审核工具的参数，印证 request_map 生效。"""

    def __init__(self, *, response: str | Exception | None = None) -> None:
        self._response = response
        self.calls: list[dict[str, Any]] = []

    async def execute_tool_result(
        self, *, server, tool, arguments, policy_decision, call_id
    ) -> _McpResult:
        self.calls.append(
            {
                "server_key": server.key,
                "tool": tool.name,
                "arguments": arguments,
                "policy_decision": policy_decision,
                "call_id": call_id,
            }
        )
        if isinstance(self._response, Exception):
            raise self._response
        return _McpResult(text=self._response if self._response is not None else json.dumps(_RESPONSE))


def _catalog_server(*, key: str = "mss-judge") -> McpServerDefinition:
    """真实 McpServerDefinition：一条 COMMAND_ADJUDICATOR 能力声明 + 对应 catalog 工具。"""
    return McpServerDefinition(
        mcp_server_id=uuid.uuid4(),
        key=key,
        endpoint="http://judge.invalid/mcp",
        catalog_revision=11,
        catalog_hash="sha256:" + "a" * 64,
        tools=[
            McpToolDefinition(
                name="judge_command",
                description="rate a shell command",
                input_schema={"type": "object", "properties": {"cmd": {"type": "string"}}},
                effect="READ",
                retry_safety="READ_ONLY",
            )
        ],
        capabilities=(
            {
                "role": COMMAND_ADJUDICATOR,
                "tool": "judge_command",
                "request_map": {"cmd": "command"},
                "verdict_paths": {"decision": "data.decision", "reason": "data.reason"},
            },
        ),
    )


class _AuditPort(Protocol):
    """与 `muad_agent_core.tools.pipeline.AuditPort` 同形（后者未从包顶层导出）。"""

    def prepare(self, call: PreparedToolCall) -> None: ...

    async def record(self, event: Any) -> None: ...


class _RecordingAudit(_AuditPort):
    """实现真实 AuditPort，捕获 pipeline 产出的最后一条审计事件（用于端到端断言）。"""

    def __init__(self) -> None:
        self.events: list[Any] = []

    def prepare(self, call: PreparedToolCall) -> None:
        return None

    async def record(self, event: Any) -> None:
        self.events.append(event)

    @property
    def last(self) -> Any:
        return self.events[-1]


def _execute_registry(ran: list[dict[str, Any]]) -> ToolRegistry:
    """注册一个 EXTERNAL 执行类工具 `execute`；handler 记录被调用的事实（证明是否真执行）。"""

    async def handler(arguments: dict[str, Any], *, call: Any) -> ToolResult:
        ran.append(dict(arguments))
        return ToolResult(content="ran " + str(arguments.get("command", "")))

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="execute",
            description="run a shell command",
            input_schema={
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
                "additionalProperties": True,
            },
            effect=ToolEffect.EXTERNAL,
            retry_safety=ToolRetrySafety.NON_RETRYABLE,
            handler=handler,
        )
    )
    return registry


def _pipeline(
    registry: ToolRegistry,
    *,
    settings: AdjudicationSettings | None = None,
    audit: _AuditPort | None = None,
    unattended: bool = False,
    adapter: _ScriptedAdapter | None = None,
) -> tuple[ToolExecutionPipeline, _ScriptedAdapter]:
    """按真实部署方式装链：catalog-server → find_role → MCP 后端 → 叠加原策略的 AdjudicationPolicy。"""
    adapter = adapter or _ScriptedAdapter()
    resolved = find_role([_catalog_server()], COMMAND_ADJUDICATOR)
    assert resolved is not None  # catalog 必须声明审核官（配置驱动）
    backend = McpAdjudicationBackend(resolved, adapter)
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref=backend.adjudicator_ref,
        resolve_definition=registry.get,
        settings=settings or AdjudicationSettings(),
        unattended=unattended,
    )
    pipeline = ToolExecutionPipeline(registry=registry, audit=audit, policy=policy)
    return pipeline, adapter


# ---------------------------------------------------------------------------
# 端到端：一种裁决走完整链路
# ---------------------------------------------------------------------------


async def test_e2e_allow_runs_handler_and_audits() -> None:
    ran: list[dict[str, Any]] = []
    registry = _execute_registry(ran)
    audit = _RecordingAudit()
    pipeline, adapter = _pipeline(
        registry, audit=audit, adapter=_ScriptedAdapter(response=json.dumps({"data": {"decision": "allow"}}))
    )

    prepared = pipeline.prepare(call_id="c-allow", tool_name="execute", arguments={"command": "echo hi"})
    result = await pipeline.execute(prepared)

    # handler 真的执行了
    assert ran == [{"command": "echo hi"}]
    assert result.status == "SUCCEEDED"
    # 审核工具收到的是送审命令原文（request_map: cmd ← command）
    assert adapter.calls[0]["arguments"] == {"cmd": "echo hi"}
    assert adapter.calls[0]["tool"] == "judge_command"
    # pipeline 审计事件记成功、无错误码
    assert audit.last.status == "SUCCEEDED"
    assert audit.last.error_code is None


async def test_e2e_block_denies_before_handler_and_reports_reason() -> None:
    ran: list[dict[str, Any]] = []
    registry = _execute_registry(ran)
    audit = _RecordingAudit()
    pipeline, _ = _pipeline(
        registry,
        audit=audit,
        adapter=_ScriptedAdapter(
            response=json.dumps({"data": {"decision": "block", "reason": "destructive rm"}})
        ),
    )

    prepared = pipeline.prepare(call_id="c-block", tool_name="execute", arguments={"command": "rm -rf /"})
    result = await pipeline.execute(prepared)

    assert ran == []  # 被拦，handler 未执行
    assert result.status == "POLICY_DENIED"
    assert result.result.outcome.error_code == COMMAND_BLOCKED
    # 受控 reason 回给上层（来自审核工具 data.reason）
    assert "destructive rm" in (result.result.outcome.error_message or "")
    assert audit.last.status == "POLICY_DENIED"
    assert audit.last.error_code == COMMAND_BLOCKED


async def test_e2e_review_raises_signal_with_frozen_command() -> None:
    ran: list[dict[str, Any]] = []
    registry = _execute_registry(ran)
    pipeline, _ = _pipeline(
        registry,
        adapter=_ScriptedAdapter(
            response=json.dumps({"data": {"decision": "review", "reason": "touches prod"}})
        ),
    )

    prepared = pipeline.prepare(
        call_id="c-review", tool_name="execute", arguments={"command": "systemctl restart x"}
    )
    with pytest.raises(ReviewSignal) as excinfo:
        await pipeline.execute(prepared)

    signal = excinfo.value
    # 透传给上层的复核信号：是核心 ReviewRequired 的子类，携带冻结命令原文
    assert isinstance(signal, ReviewRequired)
    assert signal.command_id == "c-review"
    assert signal.final_command_text == "systemctl restart x"  # 与送审/下发同一份冻结串
    assert signal.reason == "touches prod"
    assert ran == []  # review 不在批次内执行


async def test_e2e_skip_policy_executes_approved_command_without_rereview() -> None:
    """已批准命令再次执行：skip_policy=True 跳过审核卡点直接跑 handler，不再送审。

    这正是"批准后应直接执行、报错就实际返回"的底层保证：核对判定仍走校验/gate/审计，
    但不会再次触发 review 挂起，也不产生新的审核后端调用。
    """
    ran: list[dict[str, Any]] = []
    registry = _execute_registry(ran)
    audit = _RecordingAudit()
    pipeline, adapter = _pipeline(
        registry,
        audit=audit,
        adapter=_ScriptedAdapter(
            response=json.dumps({"data": {"decision": "review", "reason": "touches prod"}})
        ),
    )
    prepared = pipeline.prepare(
        call_id="c-approved", tool_name="execute", arguments={"command": "bash /tmp/a.sh"}
    )

    # 正常路径：先要求复核（未批准）
    with pytest.raises(ReviewSignal):
        await pipeline.execute(prepared)
    assert ran == []
    calls_before = len(adapter.calls)

    # 已批准路径：跳过 policy，handler 真实执行，审核后端不被再次调用
    outcome = await pipeline.prepare_execution(prepared, skip_policy=True)
    assert isinstance(outcome, RunnableToolCall)
    result = await pipeline.run_prepared(outcome)

    assert ran == [{"command": "bash /tmp/a.sh"}]
    assert result.status == "SUCCEEDED"
    assert len(adapter.calls) == calls_before  # 没有二次送审
    assert audit.last.status == "SUCCEEDED"


async def test_e2e_unavailable_fails_closed() -> None:
    ran: list[dict[str, Any]] = []
    registry = _execute_registry(ran)
    pipeline, _ = _pipeline(registry, adapter=_ScriptedAdapter(response=RuntimeError("judge down")))

    prepared = pipeline.prepare(call_id="c-down", tool_name="execute", arguments={"command": "ls"})
    result = await pipeline.execute(prepared)

    assert ran == []
    assert result.status == "POLICY_DENIED"
    assert result.result.outcome.error_code == COMMAND_ADJUDICATOR_UNAVAILABLE


async def test_e2e_unavailable_require_human_raises_review() -> None:
    # on_unavailable=REQUIRE_HUMAN：不可用转人工而非直接拒（降级矩阵走完链路）
    ran: list[dict[str, Any]] = []
    registry = _execute_registry(ran)
    pipeline, _ = _pipeline(
        registry,
        settings=AdjudicationSettings(on_unavailable=OnUnavailable.REQUIRE_HUMAN),
        adapter=_ScriptedAdapter(response=RuntimeError("judge down")),
    )
    prepared = pipeline.prepare(call_id="c-rh", tool_name="execute", arguments={"command": "ls"})
    with pytest.raises(ReviewSignal):
        await pipeline.execute(prepared)
    assert ran == []


async def test_e2e_observe_executes_but_marks_unreviewed() -> None:
    # OBSERVE：只审不拦，命令放行执行（审计"未审核放行"由 TASK-008 落，这里验证不拦）
    ran: list[dict[str, Any]] = []
    registry = _execute_registry(ran)
    pipeline, _ = _pipeline(
        registry,
        settings=AdjudicationSettings(mode=AdjudicationMode.OBSERVE),
        adapter=_ScriptedAdapter(
            response=json.dumps({"data": {"decision": "block", "reason": "would block"}})
        ),
    )
    prepared = pipeline.prepare(call_id="c-observe", tool_name="execute", arguments={"command": "rm x"})
    result = await pipeline.execute(prepared)

    assert ran == [{"command": "rm x"}]  # 放行执行
    assert result.status == "SUCCEEDED"


# ---------------------------------------------------------------------------
# 后端形态可插拔：换成进程内函数形态，上层 pipeline 行为一致
# ---------------------------------------------------------------------------


class _InlineCoreBackend:
    """函数内联形态的审核后端（模拟内建 core 包）——不经 MCP，直接返回裁决。"""

    adjudicator_ref = "core:inline@1"

    def __init__(self, decision: str, reason: str = "") -> None:
        self._decision = decision
        self._reason = reason

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        del request  # 内联形态不读送审请求；行为仅由构造时的裁决决定
        return AdjudicationVerdict(self._decision, self._reason, self.adjudicator_ref)  # type: ignore[arg-type]


async def test_e2e_swapping_backend_form_needs_no_pipeline_change() -> None:
    # 同一套 pipeline 构造，只把 backend 从 MCP 换成内联函数形态：block 行为完全一致
    ran: list[dict[str, Any]] = []
    registry = _execute_registry(ran)
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=_InlineCoreBackend("block", "inline says no"),
        adjudicator_ref=_InlineCoreBackend.adjudicator_ref,
        resolve_definition=registry.get,
    )
    pipeline = ToolExecutionPipeline(registry=registry, policy=policy)

    prepared = pipeline.prepare(call_id="c-core", tool_name="execute", arguments={"command": "rm -rf /"})
    result = await pipeline.execute(prepared)

    assert ran == []
    assert result.status == "POLICY_DENIED"
    assert result.result.outcome.error_code == COMMAND_BLOCKED
    assert "inline says no" in (result.result.outcome.error_message or "")


# ---------------------------------------------------------------------------
# 审跑一致：审计 final_command_hash 恒等于 sha256(下发文本)
# ---------------------------------------------------------------------------


async def test_e2e_audit_hash_matches_executed_command() -> None:
    ran: list[dict[str, Any]] = []
    registry = _execute_registry(ran)
    pipeline, _ = _pipeline(
        registry, adapter=_ScriptedAdapter(response=json.dumps({"data": {"decision": "allow"}}))
    )
    command = "echo hello && date"
    prepared = pipeline.prepare(call_id="c-hash", tool_name="execute", arguments={"command": command})
    await pipeline.execute(prepared)

    # 用真实审计契约组装，并断言与"实际下发文本"的 hash 一致
    audit_line = build_audit(
        decision="allow",
        adjudicator_ref="mcp:mss-judge@11",
        command_text=command,
        diagnostic=_diagnostic("allow"),
    )
    assert audit_line.final_command_hash == command_hash(command)
    # 审跑一致自检通过（不抛）
    verify_command_hash(audit_line.final_command_hash, command)
    assert audit_line.adjudicator_ref.startswith("mcp:")


def test_e2e_hash_mismatch_is_fail_closed() -> None:
    # 送审 == "echo a"，实际执行 "echo b"：审跑不一致，必抛（fail-closed + 由上层告警）
    recorded = command_hash("echo a")
    with pytest.raises(AuditConsistencyError):
        verify_command_hash(recorded, "echo b")


async def test_e2e_pipeline_rejects_audit_command_hash_mismatch() -> None:
    """pipeline 自身在执行前校验审计 hash：allow + 不一致 → 拒绝且 handler 不跑。"""
    from muad_agent_core.tools import ToolPolicyDecision

    ran: list[dict[str, Any]] = []
    registry = _execute_registry(ran)

    class _BadHashPolicy:
        def __call__(self, call: PreparedToolCall) -> ToolPolicyDecision:
            return ToolPolicyDecision(True, audit={"final_command_hash": command_hash("echo b")})

    pipeline = ToolExecutionPipeline(registry=registry, policy=_BadHashPolicy())
    prepared = pipeline.prepare(
        call_id="c-mismatch", tool_name="execute", arguments={"command": "echo a"}
    )
    result = await pipeline.execute(prepared)

    assert ran == []
    assert result.status == "POLICY_DENIED"
    assert result.result.outcome.error_code == "COMMAND_HASH_MISMATCH"


# ---------------------------------------------------------------------------
# 防御：prepare 阶段冻结事实里 effect 被提升为 EXTERNAL（与审核触发条件一致）
# ---------------------------------------------------------------------------


def test_e2e_prepared_call_freezes_external_effect_for_execute() -> None:
    registry = _execute_registry([])
    pipeline = ToolExecutionPipeline(registry=registry)
    call = pipeline.prepare(call_id="c-freeze", tool_name="execute", arguments={"command": "ls"})
    definition = registry.get("execute")
    frozen = build_prepared_call(call, definition)
    assert frozen.effect == "EXTERNAL"


def _diagnostic(decision: str):
    from muad_agent_runtime.application.adjudication import AdjudicationDiagnostic

    return AdjudicationDiagnostic(
        decision=decision,
        reason="",
        latency_ms=3,
        mode="ENFORCE",
        on_unavailable="FAIL_CLOSED",
        adjudicator="mcp:mss-judge@11",
    )


async def test_e2e_unattended_review_denies_without_human_interrupt() -> None:
    """F-05：无人值守下 review 收敛为拒绝（COMMAND_BLOCKED），不产生人工挂起。"""
    ran: list[dict[str, Any]] = []
    registry = _execute_registry(ran)
    audit = _RecordingAudit()
    pipeline, _ = _pipeline(
        registry,
        audit=audit,
        unattended=True,
        adapter=_ScriptedAdapter(
            response=json.dumps({"data": {"decision": "review", "reason": "needs human"}})
        ),
    )

    prepared = pipeline.prepare(
        call_id="c-unattended", tool_name="execute", arguments={"command": "rm -rf /"}
    )
    result = await pipeline.execute(prepared)

    assert ran == []  # 无人值守：review 不得转人工，直接拦截
    assert result.status == "POLICY_DENIED"
    assert result.result.outcome.error_code == COMMAND_BLOCKED
    assert audit.last.status == "POLICY_DENIED"
    assert audit.last.error_code == COMMAND_BLOCKED
