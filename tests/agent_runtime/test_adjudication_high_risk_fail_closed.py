"""TASK-006：MCP 缺审核官时 normal 仍不审，但 Run/当前 high 改按 fail-closed 处置。"""

from __future__ import annotations

import uuid
from typing import Any

from muad_agent_core.adjudication import AdjudicationMode, AdjudicationSettings, DomainMode
from muad_agent_core.adjudication.settings import OnUnavailable
from muad_agent_core.tools import (
    PreparedToolCall,
    ToolDefinition,
    ToolEffect,
    ToolRegistry,
)
from muad_agent_runtime.application.executor import ExecutorRequest, _adjudication_policy
from muad_contracts import (
    ResolvedAgent,
    ResolvedModel,
    ResolvedSkill,
    SkillExecutionMode,
    SkillSource,
)
from muad_contracts.tool_runtime import ToolRetrySafety


def _definition() -> ToolDefinition:
    async def handler(arguments: dict[str, Any], *, call: Any) -> Any:  # pragma: no cover
        raise AssertionError

    return ToolDefinition(
        name="execute",
        description="run",
        input_schema={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "target": {"type": "string"},
                "skill_key": {"type": "string"},
                "argv": {"type": "array", "items": {"type": "string"}},
            },
        },
        effect=ToolEffect.EXTERNAL,
        retry_safety=ToolRetrySafety.NON_RETRYABLE,
        handler=handler,
    )


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(_definition())
    return registry


def _skill(risk_level: str = "high") -> ResolvedSkill:
    return ResolvedSkill(
        skill_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        key="s1",
        name="Skill 1",
        risk_level=risk_level,  # type: ignore[arg-type]
        description="demo",
        version="1.0.0",
        checksum="sha256:" + "0" * 64,
        storage_key="skills/s1",
        execution_mode=SkillExecutionMode.ASYNC,
        source=SkillSource.ADMIN,
    )


def _request(
    *, skills: tuple[ResolvedSkill, ...] = (), settings: AdjudicationSettings | None = None,
    effective_risk: str | None = None,
) -> ExecutorRequest:
    return ExecutorRequest(
        agent=ResolvedAgent(id=uuid.uuid4(), key="agent", revision=1, instructions="hi"),
        model=ResolvedModel(
            id=uuid.uuid4(),
            revision=1,
            model_id="gpt-test",
            base_url="https://example.invalid",
        ),
        input_text="hi",
        is_cancel_requested=lambda: False,
        skills=skills,
        adjudication=settings,
        effective_risk=effective_risk,
    )


def _skill_call(key: str = "s1") -> PreparedToolCall:
    return PreparedToolCall(
        call_id="c-skill",
        tool_name="execute",
        arguments={"target": "skill", "skill_key": key, "argv": ["echo", "hi"]},
        args_hash="h",
    )


def _command_call(command: str = "ls") -> PreparedToolCall:
    return PreparedToolCall(
        call_id="c-cmd", tool_name="execute", arguments={"command": command}, args_hash="h"
    )


async def test_unconfigured_mcp_normal_call_keeps_base_policy_unreviewed() -> None:
    settings = AdjudicationSettings(mode=AdjudicationMode.ENFORCE)
    request = _request(skills=(_skill("normal"),), settings=settings)
    policy = _adjudication_policy(request, _registry(), None)
    decision = await policy(_command_call())
    assert decision.allowed is True  # 未配置审核官 = normal 不审
    assert decision.audit is None


async def test_unconfigured_mcp_normal_skill_keeps_base_policy() -> None:
    settings = AdjudicationSettings(mode_skill=DomainMode.HIGH_RISK_ONLY)
    request = _request(skills=(_skill("normal"),), settings=settings)
    policy = _adjudication_policy(request, _registry(), None)
    decision = await policy(_skill_call())
    assert decision.allowed is True
    assert decision.audit is None


async def test_unconfigured_mcp_high_risk_skill_fails_closed() -> None:
    settings = AdjudicationSettings(mode=AdjudicationMode.ENFORCE)
    request = _request(skills=(_skill("high"),), settings=settings)
    policy = _adjudication_policy(request, _registry(), None)
    decision = await policy(_skill_call())
    assert decision.allowed is False
    assert decision.error_code == "COMMAND_ADJUDICATOR_UNAVAILABLE"


async def test_unconfigured_mcp_run_high_forces_fail_closed_on_normal_command() -> None:
    # Run 已 high（例如恢复的 Run）：普通命令也不再 fail-open，按 on_unavailable 收敛。
    settings = AdjudicationSettings(mode_chat=DomainMode.OFF)
    request = _request(settings=settings, effective_risk="high")
    policy = _adjudication_policy(request, _registry(), None)
    decision = await policy(_command_call())
    assert decision.allowed is False
    assert decision.error_code == "COMMAND_ADJUDICATOR_UNAVAILABLE"


async def test_unconfigured_mcp_high_skill_fail_open_setting_allows() -> None:
    settings = AdjudicationSettings(
        mode=AdjudicationMode.ENFORCE, on_unavailable=OnUnavailable.FAIL_OPEN
    )
    request = _request(skills=(_skill("high"),), settings=settings)
    policy = _adjudication_policy(request, _registry(), None)
    decision = await policy(_skill_call())
    assert decision.allowed is True  # on_unavailable=FAIL_OPEN 时按降级矩阵放行


async def test_unconfigured_mcp_global_off_total_switch_allows_high_skill() -> None:
    settings = AdjudicationSettings(mode=AdjudicationMode.OFF)
    request = _request(skills=(_skill("high"),), settings=settings)
    policy = _adjudication_policy(request, _registry(), None)
    decision = await policy(_skill_call())
    assert decision.allowed is True
    assert decision.audit is None
