"""TASK-006：Run 作用域域判定、前向窗口强制送审与 intent_unknown 处置（FEAT-03/05/12）。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest
from muad_agent_core.adjudication import (
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationSettings,
    AdjudicationVerdict,
    DomainMode,
    ReviewSignal,
)
from muad_agent_core.tools import (
    PreparedToolCall,
    ToolDefinition,
    ToolEffect,
    ToolPolicyDecision,
)
from muad_agent_runtime.application.executor import _RunScopeAdjudicationPolicy
from muad_contracts import ResolvedSkill, SkillExecutionMode, SkillSource
from muad_contracts.tool_runtime import ToolRetrySafety


@dataclass
class _Backend:
    decision: str = "block"
    calls: list[AdjudicationRequest] = field(default_factory=list)

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        self.calls.append(request)
        return AdjudicationVerdict(self.decision, "ok")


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


def _skill(key: str, risk_level: str) -> ResolvedSkill:
    return ResolvedSkill(
        skill_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        key=key,
        name=key,
        risk_level=risk_level,  # type: ignore[arg-type]
        description="demo",
        version="1.0.0",
        checksum="sha256:" + "0" * 64,
        storage_key=f"skills/{key}",
        execution_mode=SkillExecutionMode.ASYNC,
        source=SkillSource.ADMIN,
    )


def _skill_call(key: str) -> PreparedToolCall:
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


def _wrapper(
    backend: _Backend,
    skills: list[ResolvedSkill],
    *,
    settings: AdjudicationSettings | None = None,
    unattended: bool = False,
    effective_risk: str | None = None,
) -> _RunScopeAdjudicationPolicy:
    policy = AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref="mcp:x@1",
        resolve_definition=lambda name: _definition(),
        settings=settings or AdjudicationSettings(),
    )
    return _RunScopeAdjudicationPolicy(
        policy=policy,
        base=lambda call: ToolPolicyDecision(True),
        skills={skill.key: skill for skill in skills},
        unattended=unattended,
        effective_risk=effective_risk,
        run_id=None,
    )


async def test_high_risk_skill_raises_run_risk_and_forces_review_under_domain_off() -> None:
    # A1 先升再审：高危 skill 即使 MODE_SKILL=OFF 也被强制送审并拦截。
    backend = _Backend("block")
    wrapper = _wrapper(
        backend,
        [_skill("high", "high")],
        settings=AdjudicationSettings(mode_skill=DomainMode.OFF),
    )
    decision = await wrapper(_skill_call("high"))
    assert decision.allowed is False
    assert wrapper.effective_risk == "high"
    assert len(backend.calls) == 1
    assert backend.calls[0].tool_name == "execute"


async def test_normal_chat_call_under_chat_off_skips_backend() -> None:
    backend = _Backend("block")
    wrapper = _wrapper(backend, [], settings=AdjudicationSettings(mode_chat=DomainMode.OFF))
    decision = await wrapper(_command_call())
    assert decision.allowed is True
    assert backend.calls == []
    assert wrapper.effective_risk is None  # 未调用 skill，前向窗口未开


async def test_normal_skill_in_high_risk_only_skips_backend() -> None:
    backend = _Backend("block")
    wrapper = _wrapper(
        backend,
        [_skill("normal", "normal")],
        settings=AdjudicationSettings(mode_skill=DomainMode.HIGH_RISK_ONLY),
    )
    decision = await wrapper(_skill_call("normal"))
    assert decision.allowed is True
    assert wrapper.effective_risk == "normal"  # 进入 skill 窗口（normal）
    assert backend.calls == []


async def test_run_effective_high_forces_followup_calls_even_under_domain_off() -> None:
    # B-07：Run 已 high，其后普通命令即使域档位 OFF 也强制按 ENFORCE 送审。
    backend = _Backend("block")
    wrapper = _wrapper(
        backend,
        [_skill("normal", "normal")],
        settings=AdjudicationSettings(mode_skill=DomainMode.OFF),
        effective_risk="high",
    )
    decision = await wrapper(_command_call())
    assert decision.allowed is False
    assert len(backend.calls) == 1


async def test_missing_skill_in_catalog_defaults_high_fail_safe() -> None:
    backend = _Backend("block")
    wrapper = _wrapper(
        backend, [], settings=AdjudicationSettings(mode_skill=DomainMode.HIGH_RISK_ONLY)
    )
    decision = await wrapper(_skill_call("unknown"))
    assert decision.allowed is False
    assert wrapper.effective_risk == "high"
    assert len(backend.calls) == 1


async def test_intent_unknown_in_chat_channel_suspends_for_human() -> None:
    backend = _Backend("allow")
    wrapper = _wrapper(backend, [], unattended=False)
    with pytest.raises(ReviewSignal):
        await wrapper(
            PreparedToolCall(call_id="c-empty", tool_name="execute", arguments={}, args_hash="h")
        )
    assert backend.calls == []  # 意图不可判不依赖后端裁决


async def test_intent_unknown_in_async_channel_is_denied() -> None:
    backend = _Backend("allow")
    wrapper = _wrapper(backend, [], unattended=True)
    decision = await wrapper(
        PreparedToolCall(call_id="c-empty", tool_name="execute", arguments={}, args_hash="h")
    )
    assert decision.allowed is False
    assert decision.error_code == "COMMAND_BLOCKED"
    assert backend.calls == []
