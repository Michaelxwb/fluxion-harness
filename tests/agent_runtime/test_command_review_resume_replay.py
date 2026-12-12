"""命令审核人工闭环：批准→原样重放不二次审；拒绝→强制拦截。

覆盖 TASK-006 返工后的真实接线：resolve_generic_interrupts 落人工裁决 →
_synthesize_review_outcomes 回填 review_outcome → AdjudicationPolicy 据此
跳过/拦截，且两种情况都不再调用审核后端。
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from muad_agent_core.tools import PreparedToolCall, ToolDefinition, ToolEffect
from muad_agent_runtime.application.adjudication import (
    AdjudicationMode,
    AdjudicationPolicy,
    AdjudicationRequest,
    AdjudicationSettings,
    AdjudicationVerdict,
)
from muad_agent_runtime.application.adjudication.card import COMMAND_REVIEW_INTERRUPT
from muad_agent_runtime.application.adjudication.replay import (
    approved_call_ids,
    rejected_call_ids,
)
from muad_agent_runtime.application.execution_checkpoint import _synthesize_review_outcomes
from muad_agent_runtime.application.run_resume import resolve_generic_interrupts
from muad_agent_runtime.infrastructure.models.runtime import RunInterrupt
from muad_contracts.tool_runtime import ToolRetrySafety

from tests.agent_runtime.memory_confirmation_support import source


class _CountingBackend:
    def __init__(self) -> None:
        self.calls: list[AdjudicationRequest] = []

    async def adjudicate(self, request: AdjudicationRequest) -> AdjudicationVerdict:
        self.calls.append(request)
        return AdjudicationVerdict("review", "should not be reached")


def _review_interrupt(run: Any, call_id: str) -> RunInterrupt:
    return RunInterrupt(
        id=uuid.uuid4(),
        tenant_id=run.tenant_id,
        run_id=run.id,
        conversation_id=run.conversation_id,
        interrupt_type=COMMAND_REVIEW_INTERRUPT,
        prompt_text="命令执行需人工确认",
        options_json=[],
        proposal_json={"tool_call_id": call_id, "command": "rm -rf /"},
        status="WAITING",
    )


def _pending(call_id: str) -> tuple[dict[str, Any], ...]:
    return (
        {
            "tool_call_id": call_id,
            "tool_name": "execute",
            "adjudication": "review",
            "review_outcome": None,
            "dispatched": False,
        },
    )


def _definition() -> ToolDefinition:
    async def handler(arguments: dict[str, Any], *, call: Any) -> Any:  # pragma: no cover
        return None

    return ToolDefinition(
        name="execute",
        description="run",
        input_schema={"type": "object", "properties": {"command": {"type": "string"}}},
        effect=ToolEffect.EXTERNAL,
        retry_safety=ToolRetrySafety.NON_RETRYABLE,
        handler=handler,
    )


def _policy(
    *, approved: frozenset[str], rejected: frozenset[str], backend: _CountingBackend
) -> AdjudicationPolicy:
    return AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref="so:x@1",
        resolve_definition=lambda _name: _definition(),
        approved_reviews=approved,
        rejected_reviews=rejected,
        settings=AdjudicationSettings(mode=AdjudicationMode.ENFORCE),
    )


async def _resolved_outcomes(
    async_tool_database: Any, raw_input: str, call_id: str
) -> tuple[dict[str, Any], ...]:
    factory, run, _identity, submission_id = await source(async_tool_database)
    async with factory() as session:
        interrupt = _review_interrupt(run, call_id)
        session.add(interrupt)
        await session.commit()

        await resolve_generic_interrupts(
            session, run, [interrupt], raw_input, submission_id=submission_id
        )
        await session.commit()

        return await _synthesize_review_outcomes(session, run, _pending(call_id))


@pytest.mark.asyncio
async def test_approved_command_replays_without_review(async_tool_database: Any) -> None:
    call_id = "call_ok"
    merged = await _resolved_outcomes(async_tool_database, "批准", call_id)

    approved = approved_call_ids(merged)
    assert approved == frozenset({call_id})

    backend = _CountingBackend()
    call = PreparedToolCall(
        call_id=call_id, tool_name="execute", arguments={"command": "ls"}, args_hash="h"
    )
    decision = await _policy(
        approved=approved, rejected=frozenset(), backend=backend
    )(call)

    assert decision.allowed is True
    assert backend.calls == []  # 批准后同一 call 不再送审


@pytest.mark.asyncio
async def test_rejected_command_is_blocked_without_review(async_tool_database: Any) -> None:
    call_id = "call_no"
    merged = await _resolved_outcomes(async_tool_database, "拒绝", call_id)

    rejected = rejected_call_ids(merged)
    assert rejected == frozenset({call_id})

    backend = _CountingBackend()
    call = PreparedToolCall(
        call_id=call_id, tool_name="execute", arguments={"command": "rm -rf /"}, args_hash="h"
    )
    decision = await _policy(
        approved=frozenset(), rejected=rejected, backend=backend
    )(call)

    assert decision.allowed is False
    assert decision.error_code == "COMMAND_BLOCKED"
    assert backend.calls == []  # 拒绝强制拦截，也不再送审
