"""回归：任务通道不把裁决角色工具（COMMAND_ADJUDICATOR）暴露给模型。

与 chat 侧 `_model_visible_mcp_servers` 对齐：审核由平台执行前强制做；
把 `adjudicate_risk_scan` 暴露给模型会导致“自审自述、审完不执行”。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import muad_agent_worker.application.agentic.tools as tools_mod
from muad_agent_core.tools.registry import ToolRegistry


def test_adjudicator_role_tool_not_exposed_to_model(monkeypatch) -> None:
    server_id = uuid.uuid4()
    server = SimpleNamespace(
        server_id=server_id,
        key="cmdinspect",
        capabilities=[{"role": "COMMAND_ADJUDICATOR", "tool": "adjudicate_risk_scan"}],
        definitions=[
            {"name": "adjudicate_risk_scan", "description": "judge", "input_schema": {}},
            {"name": "lookup", "description": "look up", "input_schema": {}},
        ],
    )
    frozen = SimpleNamespace(snapshot=SimpleNamespace(mcp=[server], tools=()))
    allowlist = {
        tools_mod.allowlist_key(
            "MCP", tool_name="adjudicate_risk_scan", server_key="cmdinspect"
        ),
        tools_mod.allowlist_key("MCP", tool_name="lookup", server_key="cmdinspect"),
    }
    monkeypatch.setattr(
        tools_mod, "frozen_mcp_tool_schema", lambda _server, _name: {"type": "object"}
    )
    monkeypatch.setattr(tools_mod, "mcp_tool_trust", lambda *_a, **_k: None)

    registry = ToolRegistry()
    allowed: dict = {}
    tools_mod._register_mcp(
        frozen, registry, allowed, allowlist, {server_id}, mcp=object()
    )

    names = set(allowed)
    assert all("adjudicate_risk_scan" not in name for name in names)
    assert any("lookup" in name for name in names)
