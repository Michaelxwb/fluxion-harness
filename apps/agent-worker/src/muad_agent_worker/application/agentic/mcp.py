"""冻结 MCP catalog 的 Worker 消费：ToolRegistry 注册 + Streamable HTTP `tools/call`。

- 工具定义只来自快照：本模块**不执行** `tools/list`，也不查询当前 catalog；
- 认证值在恢复时按 API-09 解析（快照只有 `secret_header` 与非密 headers）；
- 每次 `tools/call` 都显式带 Accept 与认证头：借用装配根的共享池客户端没有本会话默认头。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from muad_agent_core.adjudication import AdjudicationBackend

import httpx
from muad_contracts import SnapshotMcpServer, SnapshotTool
from muad_logging import get_logger
from muad_platform_sdk.mcp_audit import McpAuditPort
from muad_platform_sdk.mcp_content import McpArtifactWriter, McpResult

logger = get_logger("muad_agent_worker.application.agentic.mcp")

JSON_RPC_VERSION = "2.0"
MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_ACCEPT = "application/json, text/event-stream"
MCP_CLIENT_NAME = "muad-agent-worker"
DEFAULT_TIMEOUT_SEC = 10.0
MCP_TOOL_PREFIX = "mcp"


class McpToolError(RuntimeError):
    """MCP 传输/协议/工具执行失败；只携带共享 client 的稳定 code。"""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        retryable: bool = False,
        status_code: int | None = None,
        retry_after: str | None = None,
        sent: bool = False,
        outcome_known: bool = True,
    ) -> None:
        self.code, self.detail = code, detail
        self.retryable = retryable
        self.status_code = status_code
        self.retry_after = retry_after
        self.sent = sent
        self.outcome_known = outcome_known
        super().__init__(f"{code}: {detail}")


def mcp_tool_name(server_key: str, tool_name: str) -> str:
    """与 Runtime/目录同一命名：`mcp::<server_key>::<tool_name>`。"""
    return f"{MCP_TOOL_PREFIX}::{server_key}::{tool_name}"


@dataclass(frozen=True, slots=True)
class McpServerRuntime:
    """一个冻结 server 的执行事实：非密 headers + 认证值（只在内存）。"""

    server: SnapshotMcpServer
    auth_secret: str | None


class McpToolBox:
    """Frozen MCP server pool backed by the shared McpClient (singleflight init)."""

    def __init__(
        self,
        servers: Mapping[UUID, McpServerRuntime],
        client: httpx.AsyncClient,
        *,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        audit: McpAuditPort | None = None,
        artifact_writer: McpArtifactWriter | None = None,
    ) -> None:
        from muad_platform_sdk.mcp_client import McpClient

        self._servers = dict(servers)
        self._artifact_writer = artifact_writer
        self._client = McpClient(
            client,
            timeout_sec=timeout_sec,
            audit=audit,
            artifact_writer=artifact_writer,
            client_name=MCP_CLIENT_NAME,
        )

    async def call(
        self,
        server_id: UUID,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        retry_safety: Any = None,
        call_id: str = "mcp",
    ) -> McpResult:
        from muad_contracts import ToolRetrySafety
        from muad_platform_sdk.mcp_client import McpError, McpServerConfig

        runtime = self._servers.get(server_id)
        if runtime is None:
            raise McpToolError(
                "MCP_SERVER_UNAVAILABLE", "frozen MCP server is not configured"
            )
        server = runtime.server
        config = McpServerConfig(
            server_id=server.server_id,
            key=server.key,
            endpoint=server.endpoint,
            headers=dict(server.headers),
            secret_header=server.secret_header,
            auth_secret=runtime.auth_secret,
        )
        try:
            result = await self._client.call(
                config,
                tool_name,
                arguments,
                retry_safety=retry_safety or ToolRetrySafety.NON_RETRYABLE,
                call_id=call_id,
            )
        except McpError as exc:
            raise McpToolError(
                exc.code, exc.message,
                retryable=exc.retryable,
                status_code=exc.status_code,
                retry_after=exc.retry_after,
                sent=exc.sent,
                outcome_known=exc.outcome_known,
            ) from exc
        if result.artifacts and self._artifact_writer is None:
            raise McpToolError(
                "MCP_ARTIFACT_UNAVAILABLE",
                "MCP media requires an artifact writer",
                sent=True,
            )
        return result


def frozen_mcp_tool_schema(server: SnapshotMcpServer, tool_name: str) -> dict[str, Any] | None:
    """从冻结 definitions 取该工具的完整 input schema（不查当前 catalog）。"""
    for definition in server.definitions:
        if definition.get("name") != tool_name:
            continue
        schema = definition.get("inputSchema") or definition.get("input_schema")
        if isinstance(schema, Mapping):
            return dict(schema)
    return None


def mcp_tool_trust(tools: tuple[SnapshotTool, ...], tool_name: str) -> SnapshotTool | None:
    """冻结的信任事实（retry_safety / schema_hash）；同名多源时取第一条 MCP 记录。"""
    for tool in tools:
        if tool.source == "MCP" and tool.tool_name == tool_name:
            return tool
    return None


# ---------------------------------------------------------------------------
# 命令审核：把冻结 MCP catalog 里声明 COMMAND_ADJUDICATOR 的 server 接成审核后端
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _AdjudicatorTool:
    name: str
    retry_safety: str


@dataclass(frozen=True)
class _AdjudicatorServer:
    """`find_role` / `McpAdjudicationBackend` / 适配器依赖的最小服务视图（鸭子类型）。"""

    mcp_server_id: UUID
    key: str
    endpoint: str
    headers: Mapping[str, str]
    secret_header: str | None
    auth_secret: str | None
    catalog_revision: int
    tools: tuple[_AdjudicatorTool, ...]
    capabilities: tuple[dict[str, Any], ...]


def declares_role(server: SnapshotMcpServer, role: str) -> bool:
    """快照 server 是否在冻结能力声明里声明了某角色（用于决定是否解析其凭据）。"""
    return any(
        isinstance(cap, dict) and cap.get("role") == role
        for cap in (server.capabilities or ())
    )


def _adjudicator_server(server: SnapshotMcpServer, auth_secret: str | None) -> _AdjudicatorServer:
    tools = tuple(
        _AdjudicatorTool(name=str(defn.get("name", "")), retry_safety=str(defn.get("retry_safety", "")))
        for defn in (server.definitions or ())
        if isinstance(defn, dict) and defn.get("name")
    )
    return _AdjudicatorServer(
        mcp_server_id=server.server_id,
        key=server.key,
        endpoint=server.endpoint,
        headers=dict(server.headers or {}),
        secret_header=server.secret_header,
        auth_secret=auth_secret,
        catalog_revision=int(server.catalog_revision or 0),
        tools=tools,
        capabilities=tuple(server.capabilities or ()),
    )


class McpAdjudicationAdapter:
    """`McpAdjudicationBackend` 的 worker 适配器：复用 `McpToolBox.call` 走冻结 catalog 的 `tools/call`。

    不引入第二套 MCP 客户端；`McpToolBox` 已带上审核官 server 的认证（secret_header + auth_secret）。
    """

    def __init__(self, box: McpToolBox) -> None:
        self._box = box

    async def execute_tool_result(
        self,
        *,
        server: _AdjudicatorServer,
        tool: _AdjudicatorTool,
        arguments: Mapping[str, Any],
        policy_decision: str,
        call_id: str = "adjudicate",
    ) -> McpResult:
        from muad_contracts import ToolRetrySafety

        retry = (
            ToolRetrySafety.IDEMPOTENT
            if tool.retry_safety.strip().upper() == "RETRYABLE"
            else ToolRetrySafety.NON_RETRYABLE
        )
        return await self._box.call(
            server.mcp_server_id,
            tool.name,
            dict(arguments),
            retry_safety=retry,
            call_id=call_id,
        )


def build_mcp_adjudicator(
    servers: Sequence[SnapshotMcpServer],
    secret_by_id: Mapping[UUID, str | None],
    box: McpToolBox,
) -> AdjudicationBackend | None:
    """从冻结 MCP server 里按 `COMMAND_ADJUDICATOR` 角色选出审核官并装成后端。

    找不到声明该角色的 server → 返回 None（调用方按"不可用"处理，无人值守下拒）。
    """
    from muad_agent_core.adjudication import (
        COMMAND_ADJUDICATOR,
        McpAdjudicationBackend,
        find_role,
    )

    defined = [_adjudicator_server(s, secret_by_id.get(s.server_id)) for s in servers]
    resolved = find_role(defined, COMMAND_ADJUDICATOR)
    if resolved is None:
        return None
    return McpAdjudicationBackend(resolved, McpAdjudicationAdapter(box))


class SnapshotMcpAdjudicatorFactory:
    """从任务/执行快照的 `mcp` 目录按 `COMMAND_ADJUDICATOR` 角色装 MCP 审核官。

    与聊天/AGENTIC 一致，只是技能任务无模型：用免模型的 `resolve_mcp_secrets` 取钥。
    找不到审核官 / 无凭据客户端 / 无 MCP 客户端时返回 None（调用方按不可用收敛为拒）。
    """

    def __init__(self, *, credential_resolver: Any, mcp_http: Any) -> None:
        self._credentials = credential_resolver
        self._mcp_http = mcp_http

    async def __call__(self, task: Any) -> AdjudicationBackend | None:
        from muad_agent_core.adjudication import COMMAND_ADJUDICATOR

        snapshot = getattr(task, "execution_snapshot_json", None) or {}
        raw = snapshot.get("mcp") or ()
        servers = [
            SnapshotMcpServer.model_validate(d) for d in raw if isinstance(d, Mapping)
        ]
        selected = [s for s in servers if declares_role(s, COMMAND_ADJUDICATOR)]
        tenant_id = getattr(task, "tenant_id", None)
        if not selected:
            logger.warning(
                "skill MCP adjudicator unavailable: no COMMAND_ADJUDICATOR server "
                "in snapshot (mcp_servers=%d keys=%s)",
                len(servers),
                [s.key for s in servers],
            )
            return None
        if self._credentials is None or self._mcp_http is None:
            logger.warning(
                "skill MCP adjudicator unavailable: missing credential_resolver(%s) or mcp_http(%s)",
                self._credentials is not None,
                self._mcp_http is not None,
            )
            return None
        if tenant_id is None:
            logger.warning("skill MCP adjudicator unavailable: task has no tenant_id")
            return None
        try:
            secret_by_id = await self._credentials.resolve_mcp_secrets(
                tenant_id=tenant_id,
                mcp_server_ids=tuple(s.server_id for s in selected),
            )
        except Exception:  # noqa: BLE001 - 取钥失败按"审核官不可用"收敛（unattended 下拒），不抛给执行器
            logger.warning(
                "skill MCP adjudicator credential resolution failed; treat as unavailable",
                exc_info=True,
            )
            return None
        box = McpToolBox(
            {
                s.server_id: McpServerRuntime(
                    server=s, auth_secret=secret_by_id.get(s.server_id)
                )
                for s in selected
            },
            self._mcp_http,
        )
        return build_mcp_adjudicator(selected, secret_by_id, box)


__all__ = [
    "McpServerRuntime",
    "McpToolBox",
    "McpToolError",
    "McpAdjudicationAdapter",
    "SnapshotMcpAdjudicatorFactory",
    "build_mcp_adjudicator",
    "declares_role",
    "frozen_mcp_tool_schema",
    "mcp_tool_name",
    "mcp_tool_trust",
]
