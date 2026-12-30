"""命令审核人工闭环：批准→原样重放不二次审；拒绝→强制拦截。

覆盖 TASK-006 返工后的真实接线：resolve_generic_interrupts 落人工裁决 →
_synthesize_review_outcomes 回填 review_outcome → AdjudicationPolicy 据此
跳过/拦截，且两种情况都不再调用审核后端。
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

import pytest
from muad_agent_core.adjudication.audit import command_hash
from muad_agent_core.tools import PreparedToolCall, ToolDefinition, ToolEffect
from muad_agent_core.tools.pipeline import compute_args_hash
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
from muad_agent_runtime.application.human_question import _save_command_review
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
    *, approved: frozenset[str], rejected: frozenset[str], backend: _CountingBackend,
    records: tuple[dict[str, object], ...] = (),
) -> AdjudicationPolicy:
    return AdjudicationPolicy(
        base_policy=None,
        backend=backend,
        adjudicator_ref="so:x@1",
        resolve_definition=lambda _name: _definition(),
        approved_reviews=approved,
        rejected_reviews=rejected,
        review_records=records,
        settings=AdjudicationSettings(mode=AdjudicationMode.ENFORCE),
    )


async def _resolved_outcomes(
    async_tool_database: Any, raw_input: str, call_id: str, *, review: dict[str, object] | None = None,
) -> tuple[dict[str, Any], ...]:
    factory, run, _identity, submission_id = await source(async_tool_database)
    async with factory() as session:
        if review is None:
            interrupt = _review_interrupt(run, call_id)
            session.add(interrupt)
        else:
            key, _, _ = await _save_command_review(session, run, review)
            interrupt = await session.get(RunInterrupt, key)
            assert interrupt is not None
        await session.commit()

        await resolve_generic_interrupts(
            session, run, [interrupt], raw_input, submission_id=submission_id
        )
        await session.commit()

        pending = (review,) if review is not None else _pending(call_id)
        return await _synthesize_review_outcomes(session, run, pending)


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


def _workspace_review(call: PreparedToolCall, *, strip: bool = False) -> dict[str, object]:
    command = str(call.arguments["command"])
    if strip:
        command = command.strip()
    return {
        **_pending(call.call_id)[0],
        "frozen_args": dict(call.arguments),
        "prepared_args_hash": call.args_hash,
        "final_command_text": command,
        "final_command_hash": command_hash(command),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("strip", [True, False])
async def test_replay_approval_requires_same_frozen_workspace_operation(async_tool_database, strip) -> None:
    a, b, c = (str(uuid.uuid4()) for _ in range(3))
    plain = {"target": "workspace", "command": "python report.py\n"}
    args = {**plain, "attachment_ids": [a, b]}
    call = PreparedToolCall("resume", "execute", args, compute_args_hash(args))
    merged = await _resolved_outcomes(
        async_tool_database, "批准", call.call_id, review=_workspace_review(call, strip=strip),
    )
    backend = _CountingBackend()
    policy = _policy(
        approved=approved_call_ids(merged), rejected=rejected_call_ids(merged), backend=backend,
        records=merged,
    )
    assert (await policy(call)).allowed
    changes = [
        plain,
        {**args, "attachment_ids": [a]},
        {**args, "attachment_ids": [a, b, c]},
        {**args, "attachment_ids": [b, a]},
        {**args, "attachment_ids": [a, c]},
        {**args, "platforms": ["platform"]},
        {**args, "target": "draft"},
        {**args, "command": "python report.py"},
        {**args, "command": "python other.py"},
    ]
    for changed in changes:
        for digest in (call.args_hash, compute_args_hash(changed)):
            decision = await policy(replace(call, arguments=changed, args_hash=digest))
            assert not decision.allowed and decision.error_code == "COMMAND_BLOCKED"
    assert not (await policy(replace(call, tool_name="other"))).allowed
    assert not (await policy(replace(call, args_hash="invalid"))).allowed
    assert not (await replace(policy, review_records=())(call)).allowed
    for field in ("prepared_args_hash", "final_command_hash", "final_command_text", "tool_name"):
        damaged = ({**merged[0], field: "invalid"},)
        assert not (await replace(policy, review_records=damaged)(call)).allowed
    assert backend.calls == []


@pytest.mark.asyncio
async def test_interrupt_binds_original_arguments_even_if_checkpoint_hashes_are_recomputed(
    async_tool_database,
) -> None:
    factory, run, _, submission = await source(async_tool_database)
    a, b, c = (str(uuid.uuid4()) for _ in range(3))
    plain = {"target": "workspace", "command": "python report.py"}
    args = {**plain, "attachment_ids": [a, b]}
    call = PreparedToolCall("resume", "execute", args, compute_args_hash(args))
    original = _workspace_review(call)
    async with factory() as session:
        key, _, _ = await _save_command_review(session, run, original)
        interrupt = await session.get(RunInterrupt, key)
        assert interrupt is not None
        proposal = interrupt.proposal_json
        assert proposal and proposal["workspace_inputs_hash"].startswith("sha256:")
        assert all(item not in str(proposal) for item in (a, b))
        await resolve_generic_interrupts(session, run, [interrupt], "批准", submission_id=submission)
        await session.commit()

        changes = [
            plain, {**args, "attachment_ids": [a]}, {**args, "attachment_ids": [b, a]},
            {**args, "attachment_ids": [a, c]}, {**args, "attachment_ids": [a, b, c]},
            {**args, "target": "draft"}, {**args, "platforms": ["other"]},
        ]
        altered = tuple(
            _workspace_review(replace(call, arguments=values, args_hash=compute_args_hash(values)))
            for values in changes
        )
        invalid = (
            *altered, {**original, "tool_name": "other"}, {**original, "dispatched": None},
            {**original, "dispatched": True}, {k: v for k, v in original.items() if k != "dispatched"},
        )
        decisions = await _synthesize_review_outcomes(session, run, invalid)
        assert all(row["review_outcome"] == "rejected" for row in decisions)

        for value in ({}, {"workspace_inputs_hash": "invalid"}):
            interrupt.proposal_json = {"tool_call_id": call.call_id, "command": plain["command"], **value}
            await session.commit()
            result, = await _synthesize_review_outcomes(session, run, (original,))
            assert result["review_outcome"] == "rejected"


@pytest.mark.asyncio
async def test_workspace_rejection_overrides_matching_approval(async_tool_database) -> None:
    args = {"target": "workspace", "command": "python report.py", "attachment_ids": [str(uuid.uuid4())]}
    call = PreparedToolCall("denied", "execute", args, compute_args_hash(args))
    merged = await _resolved_outcomes(
        async_tool_database, "拒绝", call.call_id, review=_workspace_review(call),
    )
    backend = _CountingBackend()
    policy = _policy(
        approved=frozenset({call.call_id}), rejected=rejected_call_ids(merged), backend=backend,
        records=merged,
    )
    decision = await policy(call)
    assert not decision.allowed and decision.error_code == "COMMAND_BLOCKED"
    assert decision.reason == "command rejected by human reviewer"
    assert backend.calls == []
