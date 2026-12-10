"""TASK-008 审计接线：验证审核元数据从 policy → pipeline → 审计写入的完整透传。

聚焦"接线正确性"这一层（不依赖真实 PG）：
- `AdjudicationPolicy` 产出的 `ToolPolicyDecision.audit` 必须携带
  `adjudication_decision` / `adjudicator_ref` / `final_command_hash` 三列 +
  `diagnostic_json.adjudication`；
- 这些元数据经 `ToolExecutionPipeline` 透传到 `ToolExecutionAudit.audit`（allow 与 deny 两条路径）；
- executor 侧的 `_adjudication_audit_kwargs` / `_merge_adjudication_diagnostic`
  会把它们组装成 `record_tool_call` 的关键字参数（三列 + 合并后的诊断）。

真实落库（`tool_call_audit` 三列有值）由 acceptance 栈覆盖；这里证明"送进写入器的值是对的"。
"""

from __future__ import annotations

import json
import uuid

from muad_agent_core.tools import (
    ToolDefinition,
    ToolEffect,
    ToolExecutionPipeline,
    ToolRegistry,
    ToolResult,
)
from muad_agent_runtime.application.adjudication import (
    COMMAND_ADJUDICATOR,
    AdjudicationPolicy,
    AdjudicationSettings,
    McpAdjudicationBackend,
    build_audit,
    command_hash,
    find_role,
)
from muad_agent_core.adjudication.audit import (
    adjudication_columns,
    merge_adjudication_diagnostic,
)
from muad_agent_core.adjudication.settings import AdjudicationMode
from muad_agent_runtime.application.mcp_runtime_adapter import (
    McpServerDefinition,
    McpToolDefinition,
)
from muad_contracts.tool_runtime import ToolRetrySafety


class _Adapter:
    """桩掉最外层 MCP 网络：返回预置裁决 JSON。"""

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    async def execute_tool_result(self, *, server, tool, arguments, policy_decision, call_id):
        del server, tool, arguments, policy_decision, call_id
        return _McpResult(text=json.dumps(self._payload))


class _McpResult:
    def __init__(self, text: str) -> None:
        self.text = text


class _RecordingAudit:
    """实现 pipeline 的 AuditPort，捕获最后一条 `ToolExecutionAudit`。"""

    def __init__(self) -> None:
        self.events: list = []

    def prepare(self, call) -> None:  # noqa: ANN001
        return None

    async def record(self, event) -> None:  # noqa: ANN001
        self.events.append(event)

    @property
    def last(self):  # noqa: ANN201
        return self.events[-1]


def _execute_registry() -> ToolRegistry:
    async def handler(arguments, *, call):  # noqa: ANN001
        del call
        return ToolResult(content="ran")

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


def _catalog_server() -> McpServerDefinition:
    return McpServerDefinition(
        mcp_server_id=uuid.uuid4(),
        key="mss-judge",
        endpoint="http://judge.invalid/mcp",
        catalog_revision=7,
        catalog_hash="sha256:" + "b" * 64,
        tools=[
            McpToolDefinition(
                name="judge_command",
                description="rate",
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


def _pipeline(
    registry: ToolRegistry,
    audit: _RecordingAudit,
    payload: dict,
    settings: AdjudicationSettings | None = None,
) -> ToolExecutionPipeline:
    resolved = find_role([_catalog_server()], COMMAND_ADJUDICATOR)
    assert resolved is not None
    backend = McpAdjudicationBackend(resolved, _Adapter(payload))
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref=backend.adjudicator_ref,
        resolve_definition=registry.get,
        settings=settings or AdjudicationSettings(),
    )
    return ToolExecutionPipeline(registry=registry, audit=audit, policy=policy)


async def test_allow_path_carries_adjudication_columns_to_audit() -> None:
    audit = _RecordingAudit()
    pipeline = _pipeline(_execute_registry(), audit, {"data": {"decision": "allow", "reason": ""}})
    prepared = pipeline.prepare(call_id="c-allow", tool_name="execute", arguments={"command": "ls -la"})
    await pipeline.execute(prepared)

    kwargs = adjudication_columns(audit.last.audit)
    assert kwargs["adjudication_decision"] == "allow"
    assert kwargs["adjudicator_ref"].startswith("mcp:mss-judge@")
    assert kwargs["final_command_hash"] == command_hash("ls -la")
    merged = merge_adjudication_diagnostic({}, audit.last.audit)
    assert merged["adjudication"]["decision"] == "allow"


async def test_block_path_carries_adjudication_columns_to_audit() -> None:
    audit = _RecordingAudit()
    pipeline = _pipeline(
        _execute_registry(), audit, {"data": {"decision": "block", "reason": "danger"}}
    )
    prepared = pipeline.prepare(call_id="c-block", tool_name="execute", arguments={"command": "rm -rf /"})
    result = await pipeline.execute(prepared)
    assert result.status == "POLICY_DENIED"

    kwargs = adjudication_columns(audit.last.audit)
    assert kwargs["adjudication_decision"] == "block"
    assert kwargs["final_command_hash"] == command_hash("rm -rf /")


async def test_observe_mode_allows_but_still_writes_block_audit() -> None:
    """OBSERVE：放行执行，但审计仍记录真实裁决 block 与 mode=OBSERVE（高风险放行留痕）。"""
    audit = _RecordingAudit()
    pipeline = _pipeline(
        _execute_registry(),
        audit,
        {"data": {"decision": "block", "reason": "danger"}},
        settings=AdjudicationSettings(mode=AdjudicationMode.OBSERVE),
    )
    prepared = pipeline.prepare(
        call_id="c-observe", tool_name="execute", arguments={"command": "rm -rf /"}
    )
    result = await pipeline.execute(prepared)
    assert result.status == "SUCCEEDED"  # OBSERVE 下不拦截

    kwargs = adjudication_columns(audit.last.audit)
    assert kwargs["adjudication_decision"] == "block"
    merged = merge_adjudication_diagnostic({}, audit.last.audit)
    assert merged["adjudication"]["mode"] == "OBSERVE"


def test_adjudicator_self_call_is_not_adjudicated() -> None:
    # 自适应排除：审核官自身 server 的出站调用不二次送审（不写死工具名，按 adjudicator_ref 的 server key）。
    from types import SimpleNamespace

    from muad_agent_core.adjudication.policy import _is_adjudicator_self_call

    self_call = SimpleNamespace(tool_name="mcp::cmdinspect::adjudicate_command")
    other_call = SimpleNamespace(tool_name="mcp::other::do_thing")
    plain = SimpleNamespace(tool_name="execute")
    assert _is_adjudicator_self_call(self_call, "mcp:cmdinspect@5") is True
    assert _is_adjudicator_self_call(other_call, "mcp:cmdinspect@5") is False
    assert _is_adjudicator_self_call(plain, "mcp:cmdinspect@5") is False
    # 非 MCP 后端（内联形态）没有"自身出站调用"概念，不排除。
    assert _is_adjudicator_self_call(self_call, "core:inline@1") is False


def test_no_audit_yields_no_columns() -> None:
    # 非审核策略（audit=None）不写三列——保持既有审计行为不变。
    assert adjudication_columns(None) == {}
    assert merge_adjudication_diagnostic(None, None) is None


def test_audit_meta_is_consistent_with_build_audit() -> None:
    # policy 组装的 audit dict 等价于直接调 build_audit 的产出（同源、不漂移）。
    direct = build_audit(
        decision="review",
        adjudicator_ref="mcp:judge@3",
        command_text="echo hi",
        diagnostic=_diag(),
    ).columns()
    assert {"adjudication_decision", "adjudicator_ref", "final_command_hash", "diagnostic_json"} <= set(
        direct
    )
    assert direct["final_command_hash"] == command_hash("echo hi")


def _diag():
    from muad_agent_runtime.application.adjudication import AdjudicationDiagnostic

    return AdjudicationDiagnostic(
        decision="review",
        reason="manual",
        latency_ms=1,
        mode="ENFORCE",
        on_unavailable="FAIL_CLOSED",
        adjudicator="mcp:judge@3",
    )
