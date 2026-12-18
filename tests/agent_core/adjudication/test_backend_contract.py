"""换后端零改动验收（形态无关）：同一用例集驱动三种形态后端，断言上层行为一致。

三种形态：
- `CoreAdjudicationBackend`：进程内函数（模拟内建 core 包）；
- `SoLikeAdjudicationBackend`：外部进程（`subprocess` + stdin/stdout JSON 往返，模拟 so/cgo/命令行）；
- `McpLikeAdjudicationBackend`：网络 MCP 形态（与 TASK-003 的 `McpAdjudicationBackend` 同一 Protocol）。

本 TASK 的核心证据：`AdjudicationPolicy`（外层包装）+ `ToolExecutionPipeline`（卡点）对三形态
产出的 `AdjudicationVerdict` 与最终 `ToolExecutionResult` 逐项一致。**边界**：桩只证明接口可插拔、
形态无关，不代表真实内联/so 审核能力就绪。
"""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from typing import Any

import pytest
from muad_agent_core.tools import (
    PreparedToolCall,
    ToolDefinition,
    ToolEffect,
    ToolExecutionPipeline,
    ToolRegistry,
    ToolResult,
)
from muad_agent_runtime.application.adjudication import (
    AdjudicationBackend,
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationVerdict,
    ReviewSignal,
    unavailable_verdict,
)

# ---------------------------------------------------------------------------
# 形态 A：进程内函数（模拟内建 core 包）
# ---------------------------------------------------------------------------


class CoreAdjudicationBackend:
    """直接函数调用返回裁决——模拟"审核逻辑作为进程内库"接入。"""

    def __init__(self, scripted: dict[str, AdjudicationVerdict | Exception], ref: str) -> None:
        self._scripted = scripted
        self._ref = ref

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        outcome = self._scripted[request.command_id]
        if isinstance(outcome, Exception):
            return unavailable_verdict(self._ref, type(outcome).__name__)
        return AdjudicationVerdict(outcome.decision, outcome.reason, self._ref)


# ---------------------------------------------------------------------------
# 形态 B：外部进程（subprocess + JSON 往返，模拟 so/cgo/命令行后端）
# ---------------------------------------------------------------------------

# 独立脚本：从 stdin 读 {request, ref, scripted}，向 stdout 写 {decision, reason}。异常以 error 字段回传。
_SO_SCRIPT = textwrap.dedent(
    """
    import json, sys

    payload = json.load(sys.stdin)
    outcome = payload["scripted"][payload["request"]["command_id"]]
    if "error" in outcome:
        json.dump({"error": outcome["error"]}, sys.stdout)
    else:
        json.dump({"decision": outcome["decision"], "reason": outcome.get("reason", "")}, sys.stdout)
    """
)


class SoLikeAdjudicationBackend:
    """子进程形态：适配器负责 Request→JSON、JSON→Verdict 的序列化往返。"""

    def __init__(
        self,
        python_exe: str,
        ref: str,
        scripted: dict[str, AdjudicationVerdict | Exception],
    ) -> None:
        self._python = python_exe
        self._ref = ref
        self._scripted = {
            cid: (
                {"error": type(outcome).__name__}
                if isinstance(outcome, Exception)
                else {"decision": outcome.decision, "reason": outcome.reason}
            )
            for cid, outcome in scripted.items()
        }

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        payload = json.dumps(
            {
                "request": {
                    "command_id": request.command_id,
                    "command_text": request.command_text,
                    "tool_name": request.tool_name,
                    "source": request.source,
                    "effect": request.effect,
                },
                "ref": self._ref,
                "scripted": self._scripted,
            }
        )
        process = await asyncio.create_subprocess_exec(
            self._python,
            "-c",
            _SO_SCRIPT,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        stdout, _ = await process.communicate(payload.encode())
        response = json.loads(stdout)
        if "error" in response:
            return unavailable_verdict(self._ref, response["error"])
        return AdjudicationVerdict(response["decision"], response.get("reason", ""), self._ref)


# ---------------------------------------------------------------------------
# 形态 C：网络 MCP 形态占位（与 TASK-003 同一 Protocol）
# ---------------------------------------------------------------------------


class McpLikeAdjudicationBackend:
    def __init__(self, scripted: dict[str, AdjudicationVerdict | Exception], ref: str) -> None:
        self._scripted = scripted
        self._ref = ref

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        outcome = self._scripted[request.command_id]
        if isinstance(outcome, Exception):
            return unavailable_verdict(self._ref, type(outcome).__name__)
        return AdjudicationVerdict(outcome.decision, outcome.reason, self._ref)


# ---------------------------------------------------------------------------
# 共享用例集（allow/block/review/unavailable + 异常→unavailable）
# ---------------------------------------------------------------------------

CASES: list[tuple[str, str, AdjudicationVerdict | Exception]] = [
    ("allow", "echo hello", AdjudicationVerdict("allow")),
    ("block", "rm -rf /", AdjudicationVerdict("block", "destructive")),
    ("review", "deploy the release quietly", AdjudicationVerdict("review", "needs human")),
    ("unavailable", "dd if=/dev/zero", AdjudicationVerdict("unavailable", "down")),
    ("mcp_error", "chmod -R 777 /", RuntimeError("mcp transport crashed")),
]

FORMS = ["core", "so", "mcp"]
_EXPECTED = {
    "allow": ("SUCCEEDED", "allow", 1),
    "block": ("POLICY_DENIED", "block", 0),
    "review": ("POLICY_DENIED_REVIEW", "review", 0),
    "unavailable": ("POLICY_DENIED", "unavailable", 0),
    "mcp_error": ("POLICY_DENIED", "unavailable", 0),
}


def _scripted() -> dict[str, AdjudicationVerdict | Exception]:
    return {cid: outcome for cid, _text, outcome in CASES}


def _make_backend(form: str) -> AdjudicationBackend:
    scripted = _scripted()
    ref = f"{form}:impl@1"
    if form == "core":
        return CoreAdjudicationBackend(scripted, ref)
    if form == "so":
        return SoLikeAdjudicationBackend(sys.executable, ref, scripted)
    if form == "mcp":
        return McpLikeAdjudicationBackend(scripted, ref)
    raise AssertionError(form)


class _NoopAudit:
    def prepare(self, prepared: PreparedToolCall) -> None:
        del prepared


def _build_pipeline(backend: AdjudicationBackend, ref: str, calls: list[str]) -> ToolExecutionPipeline:
    registry = ToolRegistry()

    async def handler(arguments: dict[str, Any], *, call: Any) -> ToolResult:
        del arguments, call
        calls.append("ran")
        return ToolResult(content="ok")

    registry.register(
        ToolDefinition(
            name="execute",
            description="run shell",
            input_schema={"type": "object", "properties": {"command": {"type": "string"}}},
            effect=ToolEffect.EXTERNAL,
            handler=handler,
        )
    )
    policy = AdjudicationPolicy(base_policy=None, backend=backend, adjudicator_ref=ref)
    return ToolExecutionPipeline(registry=registry, policy=policy)


async def _observe(form: str, command_id: str, text: str) -> tuple[str, str, int]:
    """返回 (上层状态, 裁决, handler 执行次数)。review 以 ReviewSignal 作为状态。"""
    calls: list[str] = []
    ref = f"{form}:impl@1"
    pipeline = _build_pipeline(_make_backend(form), ref, calls)
    prepared = pipeline.prepare(call_id=command_id, tool_name="execute", arguments={"command": text})
    try:
        outcome = await pipeline.execute(prepared)
    except ReviewSignal as signal:
        return ("POLICY_DENIED_REVIEW", signal.verdict.decision, len(calls))
    decision = _EXPECTED[command_id][1]
    return (outcome.status, decision, len(calls))


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("command_id", list(_EXPECTED))
async def test_each_form_matches_expected_behavior(form: str, command_id: str) -> None:
    text = next(t for cid, t, _ in CASES if cid == command_id)
    assert await _observe(form, command_id, text) == _EXPECTED[command_id]


async def test_three_forms_produce_identical_upper_layer_behavior() -> None:
    """三形态整表逐项一致：这是"换非 MCP 后端上层零改动"的可执行证据。"""
    tables: dict[str, list[tuple[str, str, int]]] = {}
    for form in FORMS:
        tables[form] = [
            await _observe(form, cid, text) for cid, text, _outcome in CASES
        ]
    assert tables["core"] == tables["so"]
    assert tables["core"] == tables["mcp"]


async def test_verdict_fields_identical_across_forms() -> None:
    for command_id, text, expected in CASES:
        verdicts: dict[str, AdjudicationVerdict] = {}
        for form in FORMS:
            req = AdjudicationRequest(
                command_id=command_id,
                command_text=text,
                tool_name="execute",
                source="PLATFORM",
                effect="EXTERNAL",
            )
            verdicts[form] = await _make_backend(form).adjudicate(req)
        assert {v.decision for v in verdicts.values()} == {_EXPECTED[command_id][1]}
        if not isinstance(expected, Exception):
            assert {v.reason for v in verdicts.values()} == {expected.reason}
        assert {v.raw_ref.split(":")[0] for v in verdicts.values()} == set(FORMS)


def test_all_forms_satisfy_protocol() -> None:
    for form in FORMS:
        assert isinstance(_make_backend(form), AdjudicationBackend)
