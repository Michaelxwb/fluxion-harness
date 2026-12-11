"""技能/批处理运行期 argv 审核（TASK-012）。

`TaskType.SKILL`/`BATCH` 由 `_run_skill` 直接经沙箱执行，不经过 agent 工具策略。
本模块提供与 C-01 同源（`task_command_preflight`）的命令文本抽取，以及复用
`AdjudicationPolicy.evaluate_text` 的送审入口，保证与聊天/任务通道判定一致。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol

from muad_agent_core.adjudication import (
    AdjudicationBackend,
    AdjudicationBackendKind,
    AdjudicationPolicy,
    AdjudicationSettings,
    BuiltinVerifyAdjudicationBackend,
    backend_adjudicator_ref,
    build_so_backend,
)
from muad_agent_core.tools import ToolPolicyDecision

from .task_command_preflight import _looks_like_command

_LOGGER = logging.getLogger(__name__)


def skill_command_text(*, argv: Sequence[str], input_json: Any) -> str:
    """与 C-01 `scan_task_command` 同源：argv 拼接；input 仅在"看起来像命令"时并入。

    `input_json` 为业务载荷（通常是 dict）时不并审，避免误扫自然语言。
    """
    parts: list[str] = []
    joined = " ".join(str(arg) for arg in argv)
    if joined.strip():
        parts.append(joined)
    if isinstance(input_json, str) and _looks_like_command(input_json):
        parts.append(input_json)
    return " && ".join(parts)


def skill_adjudication_settings(policy: Mapping[str, Any] | None) -> AdjudicationSettings:
    """优先用任务快照冻结的审核段，缺失/旧快照回退当前环境。"""
    if isinstance(policy, Mapping):
        section = policy.get("adjudication")
        if isinstance(section, Mapping):
            return AdjudicationSettings.parse(section)
    return AdjudicationSettings.from_env()


async def evaluate_skill_command(
    *,
    argv: Sequence[str],
    input_json: Any,
    settings: AdjudicationSettings,
    backend: AdjudicationBackend | None,
    call_id: str = "skill",
) -> ToolPolicyDecision:
    """技能启动前对 argv(+input) 送审；`unattended=True` 下 review/block/unavailable→拒。

    关闭审核（`settings.enabled=False`）时直接放行，交给上层调度语义。
    """
    if not settings.enabled:
        return ToolPolicyDecision(True)
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref=backend_adjudicator_ref(backend) if backend is not None else "skill:unavailable",
        settings=settings,
        unattended=True,
    )
    return await policy.evaluate_text(
        command_text=skill_command_text(argv=argv, input_json=input_json),
        tool_name="skill",
        call_id=call_id,
        source="SKILL",
    )


def build_skill_adjudicator(
    settings: AdjudicationSettings,
    *,
    mcp_backend: AdjudicationBackend | None = None,
) -> AdjudicationBackend | None:
    """按冻结矩阵选择技能审核后端。

    - `so`：`build_so_backend` 是惰性构造，路径空/库缺失都不抛，可用性在调用点判定；
    - `builtin`：启发式验证后端；
    - `mcp`：由调用方按冻结 catalog 装好后传入（需凭据 + McpToolBox 适配），缺则不可用。
    """
    if not settings.enabled:
        return None
    if settings.backend is AdjudicationBackendKind.SO:
        return build_so_backend(settings.so_path)
    if settings.backend is AdjudicationBackendKind.BUILTIN:
        return BuiltinVerifyAdjudicationBackend()
    if settings.backend is AdjudicationBackendKind.MCP:
        return mcp_backend
    return None


class SkillCommandAdjudicatorProtocol(Protocol):
    async def __call__(
        self, task: Any, argv: Sequence[str], input_json: Any
    ) -> ToolPolicyDecision: ...


class SkillAuditWriterProtocol(Protocol):
    """任务审核裁决落库 writer（TASK-013）：`record` 是旁路，失败不得抛出。"""

    async def record(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        tool_kind: str,
        decided_text: str,
        allowed: bool,
        audit: Mapping[str, Any] | None,
        arguments: Mapping[str, Any] | None = None,
        args_hash: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        latency_ms: int | None = None,
    ) -> None: ...


class SkillCommandAdjudicator:
    """`_run_skill` 启动前的送审器：读冻结矩阵、选后端、复用 `evaluate_text`。

    MCP 后端需要凭据与 MCP 客户端（任务侧免模型取 MCP 密钥是独立步骤），
    由 `mcp_backend_factory` 装配；未提供时 mcp 形态按不可用收敛为拒。
    裁决事实（allow/deny/unavailable）经 `audit_writer_factory` 落 `runtime.tool_call_audit`。
    """

    def __init__(
        self,
        *,
        mcp_backend_factory: Callable[[Any], Awaitable[AdjudicationBackend | None]] | None = None,
        audit_writer_factory: Callable[[Any], SkillAuditWriterProtocol | None] | None = None,
    ) -> None:
        self._mcp_backend_factory = mcp_backend_factory
        self._audit_writer_factory = audit_writer_factory

    async def __call__(
        self, task: Any, argv: Sequence[str], input_json: Any
    ) -> ToolPolicyDecision:
        # 延迟导入避免 application↔agentic 的导入环。
        from .agentic.tools import task_adjudication_enabled

        if not task_adjudication_enabled():
            return ToolPolicyDecision(True)
        snapshot = getattr(task, "execution_snapshot_json", None)
        policy = snapshot.get("policy") if isinstance(snapshot, Mapping) else None
        settings = skill_adjudication_settings(policy)
        if not settings.enabled:
            # 与 kill-switch/OFF 区分：这里是任务策略显式关闭审核，放行但留可见痕迹。
            _LOGGER.info(
                "skill command adjudication disabled by task policy; allowing without review"
            )
            return ToolPolicyDecision(True)
        mcp_backend = None
        if settings.backend is AdjudicationBackendKind.MCP and self._mcp_backend_factory is not None:
            mcp_backend = await self._mcp_backend_factory(task)
        backend = build_skill_adjudicator(settings, mcp_backend=mcp_backend)
        command_text = skill_command_text(argv=argv, input_json=input_json)
        call_id = str(getattr(task, "id", "skill"))
        decision = await evaluate_skill_command(
            argv=argv,
            input_json=input_json,
            settings=settings,
            backend=backend,
            call_id=call_id,
        )
        await self._write_audit(task, decision, command_text, call_id)
        return decision

    async def _write_audit(
        self,
        task: Any,
        decision: ToolPolicyDecision,
        command_text: str,
        call_id: str,
    ) -> None:
        if self._audit_writer_factory is None or decision.audit is None:
            return
        writer = self._audit_writer_factory(task)
        if writer is None:
            return
        await writer.record(
            tool_call_id=call_id,
            tool_name="skill",
            tool_kind="SKILL",
            decided_text=command_text,
            allowed=decision.allowed,
            audit=decision.audit,
            arguments={"command": command_text},
            error_code=decision.error_code,
            error_message="" if decision.allowed else decision.reason,
        )
