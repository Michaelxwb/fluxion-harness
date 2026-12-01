"""MCP 审核后端：能力角色解析 + 请求/响应映射 + 兜底，代码不认识具体 server/工具名。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from muad_agent_runtime.application.adjudication import (
    COMMAND_ADJUDICATOR,
    AdjudicationRequest,
    McpAdjudicationBackend,
    McpCapability,
    find_role,
)


# ---------------------------------------------------------------------------
# 鸭子类型的 server/tool（不依赖真实 McpServerDefinition）
# ---------------------------------------------------------------------------


@dataclass
class _Tool:
    name: str


@dataclass
class _Server:
    key: str
    catalog_revision: int = 0
    tools: list[_Tool] = field(default_factory=list)
    capabilities: tuple[dict[str, Any], ...] = ()


def _server(*, key: str = "srv-a", tool: str = "judge", caps: list[dict[str, Any]] | None = None,
            tools: list[str] | None = None) -> _Server:
    capabilities = caps if caps is not None else [
        {
            "role": COMMAND_ADJUDICATOR,
            "tool": tool,
            "request_map": {"cmd": "command", "cid": "command_id"},
            "verdict_paths": {"decision": "data.decision", "reason": "data.reason"},
        }
    ]
    return _Server(
        key=key,
        catalog_revision=7,
        tools=[_Tool(name=n) for n in (tools or [tool])],
        capabilities=tuple(capabilities),
    )


def _request() -> AdjudicationRequest:
    return AdjudicationRequest(
        command_id="call-9",
        command_text="rm -rf /tmp/x",
        tool_name="execute",
        source="PLATFORM",
        effect="EXTERNAL",
    )


# ---------------------------------------------------------------------------
# 假 adapter：记录调用参数，返回脚本化 McpResult
# ---------------------------------------------------------------------------


@dataclass
class _McpResult:
    text: str


class _Adapter:
    def __init__(self, text: str | Exception) -> None:
        self._text = text
        self.calls: list[dict[str, Any]] = []

    async def execute_tool_result(self, *, server, tool, arguments, policy_decision, call_id):
        self.calls.append(
            {
                "server": server.key,
                "tool": tool.name,
                "arguments": arguments,
                "policy_decision": policy_decision,
                "call_id": call_id,
            }
        )
        if isinstance(self._text, Exception):
            raise self._text
        return _McpResult(text=self._text)


# ---------------------------------------------------------------------------
# McpCapability.parse
# ---------------------------------------------------------------------------


def test_parse_valid_capability() -> None:
    cap = McpCapability.parse(
        {
            "role": COMMAND_ADJUDICATOR,
            "tool": "judge",
            "request_map": {"cmd": "command", "bad": "unknown_field"},
            "verdict_paths": {"decision": "data.decision", "reason": "data.reason"},
        }
    )
    assert cap is not None
    assert cap.role == COMMAND_ADJUDICATOR
    assert cap.tool == "judge"
    # 只保留可映射来源，未知来源被丢弃
    assert cap.request_map == {"cmd": "command"}
    assert cap.verdict_paths == {"decision": "data.decision", "reason": "data.reason"}


@pytest.mark.parametrize(
    "raw",
    [
        {"role": "", "tool": "judge", "verdict_paths": {"decision": "d"}},
        {"role": "R", "tool": "", "verdict_paths": {"decision": "d"}},
        {"role": "R", "tool": "judge", "verdict_paths": {}},
        {"role": "R", "tool": "judge"},
        {"role": "R", "tool": "judge", "verdict_paths": {"decision": ""}},
    ],
)
def test_parse_rejects_invalid_capability(raw: dict[str, Any]) -> None:
    assert McpCapability.parse(raw) is None


def test_parse_reason_optional() -> None:
    cap = McpCapability.parse(
        {"role": COMMAND_ADJUDICATOR, "tool": "judge", "verdict_paths": {"decision": "d"}}
    )
    assert cap is not None
    assert cap.verdict_paths == {"decision": "d"}


# ---------------------------------------------------------------------------
# find_role：配置驱动，代码不认具体 server/工具名
# ---------------------------------------------------------------------------


def test_find_role_locates_by_configuration() -> None:
    servers = [
        _server(key="random", tool="other", caps=[]),
        _server(key="judge-srv", tool="score_cmd"),
    ]
    resolved = find_role(servers, COMMAND_ADJUDICATOR)
    assert resolved is not None
    assert resolved.server.key == "judge-srv"
    assert resolved.capability.tool == "score_cmd"


def test_find_role_returns_none_when_not_declared() -> None:
    servers = [_server(key="a", caps=[]), _server(key="b", caps=[])]
    assert find_role(servers, COMMAND_ADJUDICATOR) is None


def test_find_role_ignores_other_roles() -> None:
    caps = [{"role": "SOMETHING_ELSE", "tool": "x", "verdict_paths": {"decision": "d"}}]
    servers = [_server(key="a", tool="x", caps=caps)]
    assert find_role(servers, COMMAND_ADJUDICATOR) is None


# ---------------------------------------------------------------------------
# McpAdjudicationBackend.adjudicate
# ---------------------------------------------------------------------------


async def test_adjudicate_maps_allow_and_reason() -> None:
    adapter = _Adapter(json.dumps({"data": {"decision": "block", "reason": "destructive"}}))
    backend = McpAdjudicationBackend(find_role([_server()], COMMAND_ADJUDICATOR), adapter)
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "block"
    assert verdict.reason == "destructive"
    assert verdict.raw_ref == "mcp:srv-a@7"


async def test_adjudicate_builds_arguments_from_request_map() -> None:
    adapter = _Adapter(json.dumps({"data": {"decision": "allow"}}))
    backend = McpAdjudicationBackend(find_role([_server()], COMMAND_ADJUDICATOR), adapter)
    await backend.adjudicate(_request())
    call = adapter.calls[0]
    assert call["arguments"] == {"cmd": "rm -rf /tmp/x", "cid": "call-9"}
    assert call["server"] == "srv-a"
    assert call["tool"] == "judge"
    assert call["call_id"] == "adjudicate-call-9"


async def test_adjudicate_missing_reason_is_empty() -> None:
    adapter = _Adapter(json.dumps({"data": {"decision": "allow"}}))
    backend = McpAdjudicationBackend(find_role([_server()], COMMAND_ADJUDICATOR), adapter)
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "allow"
    assert verdict.reason == ""


async def test_adjudicate_mcp_exception_is_unavailable() -> None:
    adapter = _Adapter(RuntimeError("transport down"))
    backend = McpAdjudicationBackend(find_role([_server()], COMMAND_ADJUDICATOR), adapter)
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "unavailable"
    assert verdict.raw_ref == "mcp:srv-a@7"


async def test_adjudicate_non_json_is_unavailable() -> None:
    adapter = _Adapter("not json at all")
    backend = McpAdjudicationBackend(find_role([_server()], COMMAND_ADJUDICATOR), adapter)
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "unavailable"


async def test_adjudicate_unknown_decision_value_is_unavailable() -> None:
    adapter = _Adapter(json.dumps({"data": {"decision": "maybe"}}))
    backend = McpAdjudicationBackend(find_role([_server()], COMMAND_ADJUDICATOR), adapter)
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "unavailable"


async def test_adjudicate_missing_path_is_unavailable() -> None:
    adapter = _Adapter(json.dumps({"other": {"decision": "allow"}}))
    backend = McpAdjudicationBackend(find_role([_server()], COMMAND_ADJUDICATOR), adapter)
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "unavailable"


async def test_adjudicate_tool_missing_from_catalog_is_unavailable() -> None:
    server = _server(tool="judge", tools=["something_else"])  # catalog 里没有 judge
    adapter = _Adapter(json.dumps({"data": {"decision": "allow"}}))
    backend = McpAdjudicationBackend(find_role([server], COMMAND_ADJUDICATOR), adapter)
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "unavailable"
    assert adapter.calls == []  # 未发起调用


async def test_adjudicator_ref_has_no_secret_and_carries_revision() -> None:
    backend = McpAdjudicationBackend(find_role([_server(key="k")], COMMAND_ADJUDICATOR), _Adapter("{}"))
    assert backend.adjudicator_ref == "mcp:k@7"
