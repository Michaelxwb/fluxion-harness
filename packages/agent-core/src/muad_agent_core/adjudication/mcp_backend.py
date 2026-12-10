"""MCP 形态审核后端：按能力角色从 catalog 解析审核官，代码中不出现任何 server key/工具名。

解析链（全走冻结数据，配置驱动）：
- `find_role(servers, role)` 扫 `McpServerDefinition.capabilities`，找声明了 `role` 的 server/tool/映射；
- `McpAdjudicationBackend` 用 `request_map` 组装入参、经共享 `McpClient` 调 `mcp::<server>::<tool>`、
  用 `verdict_paths` 解析 `decision`（必填）/`reason`（可选）→ `AdjudicationVerdict`；
- MCP 异常/超时/解析不到 `decision` → `unavailable`（交由 policy 按 `on_unavailable` 兜底），不抛。

能力声明形状（一条，落在 `control.mcp_server.capabilities` / `SnapshotMcpServer.capabilities`）：
    {"role": "COMMAND_ADJUDICATOR",
     "tool": "<该 server catalog 内的工具名>",
     "request_map": {"<工具入参字段>": "command" | "command_id" | "target"},
     "verdict_paths": {"decision": "data.decision", "reason": "data.reason"}}
`verdict_paths.decision` 必填，`reason` 可选；路径支持一层点路径。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .contracts import AdjudicationRequest, AdjudicationVerdict, unavailable_verdict

#: 审核能力角色（本期唯一）。
COMMAND_ADJUDICATOR = "COMMAND_ADJUDICATOR"

#: request_map 允许映射的 fluxion 内部字段（最小必需集）。
_MAPPABLE_SOURCES = frozenset({"command", "command_id", "target"})


@dataclass(frozen=True, slots=True)
class McpCapability:
    """解析后的能力声明。`request_map`/`verdict_paths` 保持原样（校验在 TASK-010 落 DB 前）。"""

    role: str
    tool: str
    request_map: dict[str, str] = field(default_factory=dict)
    verdict_paths: dict[str, str] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> McpCapability | None:
        """非法形状返回 None（缺 role/tool、或 verdict_paths 缺 decision）。"""
        role = raw.get("role")
        tool = raw.get("tool")
        if not isinstance(role, str) or not role or not isinstance(tool, str) or not tool:
            return None
        verdict_paths = raw.get("verdict_paths")
        if not isinstance(verdict_paths, dict):
            return None
        decision_path = verdict_paths.get("decision")
        if not isinstance(decision_path, str) or not decision_path:
            return None
        reason_path = verdict_paths.get("reason")
        paths: dict[str, str] = {"decision": decision_path}
        if isinstance(reason_path, str) and reason_path:
            paths["reason"] = reason_path
        request_map_raw = raw.get("request_map")
        request_map: dict[str, str] = {}
        if isinstance(request_map_raw, dict):
            for key, source in request_map_raw.items():
                if isinstance(key, str) and isinstance(source, str) and source in _MAPPABLE_SOURCES:
                    request_map[key] = source
        return cls(role=role, tool=tool, request_map=request_map, verdict_paths=paths)


@dataclass(frozen=True, slots=True)
class ResolvedAdjudicator:
    """`find_role` 的产物：定位到某个 server 的某条能力声明。"""

    server: Any  # McpServerDefinition（避免循环导入，保持鸭子类型）
    capability: McpCapability


def find_role(servers: list[Any], role: str) -> ResolvedAdjudicator | None:
    """扫描 `McpServerDefinition.capabilities`，返回声明 `role` 的第一个 server/tool/映射。

    代码不认识具体 server key/工具名——"谁是审核官"完全由配置声明。无匹配返回 None。
    """
    for server in servers:
        for raw in getattr(server, "capabilities", ()) or ():
            if not isinstance(raw, dict):
                continue
            capability = McpCapability.parse(raw)
            if capability is not None and capability.role == role:
                return ResolvedAdjudicator(server=server, capability=capability)
    return None


def _read_path(payload: Any, dotted: str) -> Any:
    """一层点路径取值（`data.decision`）；任一层缺失返回 None。"""
    current = payload
    for part in dotted.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        else:
            return None
    return current


class McpAdjudicationBackend:
    """MCP 形态：`adjudicate` 走共享 `McpRuntimeAdapter.execute_tool_result` 调审核工具。"""

    def __init__(self, resolved: ResolvedAdjudicator, adapter: Any) -> None:
        self._server = resolved.server
        self._capability = resolved.capability
        self._adapter = adapter

    @property
    def adjudicator_ref(self) -> str:
        """`mcp:<server_key>@<revision>`，写入审计 `adjudicator_ref`（不含密钥）。"""
        revision = getattr(self._server, "catalog_revision", 0) or 0
        return f"mcp:{self._server.key}@{revision}"

    def _build_arguments(self, request: AdjudicationRequest) -> dict[str, Any]:
        sources = {
            "command": request.command_text,
            "command_id": request.command_id,
            "target": request.tool_name,
        }
        arguments: dict[str, Any] = {}
        for field_name, source in self._capability.request_map.items():
            arguments[field_name] = sources.get(source, "")
        return arguments

    def _tool(self) -> Any:
        tool_name = self._capability.tool
        tools = getattr(self._server, "tools", []) or []
        for tool in tools:
            if getattr(tool, "name", None) == tool_name:
                return tool
        return None

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        ref = self.adjudicator_ref
        tool = self._tool()
        if tool is None:
            # 准入已 fail-closed，防御性兜底：工具不在冻结 catalog 内。
            return unavailable_verdict(ref, "adjudicator tool missing from catalog")
        try:
            result = await self._adapter.execute_tool_result(
                server=self._server,
                tool=tool,
                arguments=self._build_arguments(request),
                policy_decision="ALLOW",
                call_id=f"adjudicate-{request.command_id}",
            )
            payload = json.loads(result.text)
        except Exception:  # noqa: BLE001 - MCP 异常/非 JSON 文本都兜底为不可用，不抛到 handler 层
            return unavailable_verdict(ref, "adjudicator call failed or returned non-JSON")
        decision = _read_path(payload, self._capability.verdict_paths["decision"])
        if decision not in {"allow", "block", "review", "unavailable"}:
            return unavailable_verdict(ref, "adjudicator returned no decision")
        reason_path = self._capability.verdict_paths.get("reason")
        reason = _read_path(payload, reason_path) if reason_path else ""
        return AdjudicationVerdict(
            decision=decision,
            reason=reason if isinstance(reason, str) else "",
            raw_ref=ref,
            source="mcp",
        )
