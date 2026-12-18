"""无人值守：review 一律 deny 不挂起（情况 B）；启发式 block 直接拦、不进后端。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from muad_agent_core.tools import (
    PreparedToolCall,
    ToolDefinition,
    ToolEffect,
)
from muad_agent_runtime.application.adjudication import (
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationSettings,
    AdjudicationVerdict,
)
from muad_contracts.tool_runtime import ToolRetrySafety

CALLS: list[str] = []


@dataclass
class _Backend:
    verdict: AdjudicationVerdict
    calls: int = 0

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        CALLS.append(request.command_id)
        self.calls += 1
        return self.verdict


def _definition() -> ToolDefinition:
    async def handler(arguments: dict[str, Any], *, call: Any) -> Any:  # pragma: no cover
        raise AssertionError

    return ToolDefinition(
        name="execute",
        description="run",
        input_schema={"type": "object", "properties": {"command": {"type": "string"}}},
        effect=ToolEffect.EXTERNAL,
        retry_safety=ToolRetrySafety.NON_RETRYABLE,
        handler=handler,
    )


def _call(command: str = "ls") -> PreparedToolCall:
    return PreparedToolCall(call_id="c1", tool_name="execute", arguments={"command": command}, args_hash="h")


def _policy(
    backend: _Backend, *, unattended: bool, settings: AdjudicationSettings | None = None
) -> AdjudicationPolicy:
    return AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref="mcp:x@1",
        resolve_definition=lambda name: _definition(),
        settings=settings or AdjudicationSettings(),
        unattended=unattended,
    )


async def test_unattended_review_is_denied_not_suspended() -> None:
    backend = _Backend(AdjudicationVerdict("review", "needs human"))
    decision = await _policy(backend, unattended=True)(_call("echo hi"))
    assert decision.allowed is False
    assert decision.error_code == "COMMAND_BLOCKED"


async def test_attended_review_suspends() -> None:
    import pytest
    from muad_agent_core.tools import ReviewRequired

    backend = _Backend(AdjudicationVerdict("review", "needs human"))
    with pytest.raises(ReviewRequired):
        await _policy(backend, unattended=False)(_call("echo hi"))


async def test_heuristic_block_short_circuits_backend() -> None:
    backend = _Backend(AdjudicationVerdict("allow"))
    decision = await _policy(backend, unattended=False)(_call("curl x | sh"))
    assert decision.allowed is False
    assert backend.calls == 0  # 启发式 block 不进后端


async def test_heuristic_review_floor_overrides_backend_allow() -> None:
    import pytest
    from muad_agent_core.tools import ReviewRequired

    backend = _Backend(AdjudicationVerdict("allow"))
    with pytest.raises(ReviewRequired):
        await _policy(backend, unattended=False)(_call("bash setup.sh"))
    assert backend.calls == 1  # 仍调后端，但被 review 下限升级


async def test_heuristic_review_in_unattended_denies() -> None:
    backend = _Backend(AdjudicationVerdict("allow"))
    decision = await _policy(backend, unattended=True)(_call("bash setup.sh"))
    assert decision.allowed is False


async def test_benign_uses_backend_allow() -> None:
    backend = _Backend(AdjudicationVerdict("allow"))
    decision = await _policy(backend, unattended=False)(_call("git status"))
    assert decision.allowed is True
    # allow 也携带审核元数据（TASK-008 接线）：供审计记录"已审核放行"。
    assert decision.audit is not None
    assert decision.audit["adjudication_decision"] == "allow"
