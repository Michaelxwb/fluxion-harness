"""转人工挂起完整性（方案甲）：为每条待审批命令补一条 canonical TOOL_CALL 合成结果。

review 挂起的语义是"已声明、故意不执行、无结果"，默认会让 checkpoint 的完整回合校验
(声明:结果 1:1) 抛 ValueError。修复在挂起前补一条"待审批"合成结果：status=BLOCKED、
error_code=COMMAND_REVIEW_PENDING、handler_entered=False；只写 canonical 事件、不写审计。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from muad_agent_core.adjudication.audit import command_hash
from muad_agent_core.adjudication.policy import _review_subject
from muad_agent_core.agent import AgentRunner, AgentRunRequest
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.agent.recovery import (
    COMMAND_REVIEW_PENDING_CODE,
    DENIED_BEFORE_PREPARED_CODES,
    SYNTHETIC_OR_NOT_EXECUTED_CODES,
)
from muad_agent_core.agent.runner import AgentRunState, RunnerCallbacks
from muad_agent_core.hooks.pipeline import HookContext, HookEvent, HookPipeline
from muad_agent_core.model import ModelProvider
from muad_agent_core.tools import (
    PreparedToolCall,
    ReviewRequired,
    ToolCall,
    ToolDefinition,
    ToolEffect,
    ToolExecutionPipeline,
    ToolPolicyDecision,
    ToolRegistry,
    ToolResult,
)
from muad_agent_core.tools.pipeline import compute_args_hash
from muad_agent_core.tools.planner import PlannedToolCall
from muad_agent_runtime.application.async_tools.continuation_service import _pending_review_events
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent


def test_constant_is_wired_into_whitelists() -> None:
    assert COMMAND_REVIEW_PENDING_CODE == "COMMAND_REVIEW_PENDING"
    assert COMMAND_REVIEW_PENDING_CODE in DENIED_BEFORE_PREPARED_CODES
    assert COMMAND_REVIEW_PENDING_CODE in SYNTHETIC_OR_NOT_EXECUTED_CODES


def test_emits_one_synthetic_result_per_missing_pending() -> None:
    declared = CanonicalEvent(
        id=uuid4(), run_id=uuid4(), conversation_id=uuid4(), tenant_id="t1", submission_id=uuid4(),
    )
    progress = RunnerCheckpoint(pending_reviews=(
        {"tool_call_id": "call_a", "frozen_args": {"command": "list"}},
        {"tool_call_id": "call_b", "frozen_args": {"command": "show"}},
        {"tool_call_id": "done"},
        {"frozen_args": {}},
    ))
    missing = {"call_a", "call_b", "local"}
    calls = _pending_review_events(declared, missing, progress)
    assert [call.payload["tool_call_id"] for call in calls] == ["call_a", "call_b"]
    assert calls == _pending_review_events(declared, missing, progress)
    for call in calls:
        assert call.event_type == "TOOL_CALL" and call.stream_type is None
        assert call.run_id == declared.run_id and call.conversation_id == declared.conversation_id
        assert call.submission_id == declared.submission_id
        assert call.source_event_id is not None
        assert call.payload["state"] == "COMPLETED"
        assert call.payload["status"] == "BLOCKED"
        assert call.payload["handler_entered"] is False
        assert call.payload["preview"]
        outcome = call.payload["outcome"]
        assert outcome["error_code"] == COMMAND_REVIEW_PENDING_CODE
        assert outcome["business_status"] == "BLOCKED"
        assert outcome["retryable"] is False


def test_synthetic_payload_folds_as_blocked_completed_fact() -> None:
    """合成 payload 经 fold_events 折叠成 completed fact，且恢复不计失败。"""
    from muad_agent_core.agent.recovery import fold_events, replay_failure_state

    events = [
        {"event_type": "ASSISTANT_TURN", "payload": {"tool_calls": [{"id": "call_a", "name": "execute"}]}},
        {
            "event_type": "TOOL_CALL",
            "payload": {
                "tool_call_id": "call_a",
                "tool_name": "execute",
                "state": "COMPLETED",
                "status": "BLOCKED",
                "handler_entered": False,
                "content": "[待人工审批]",
                "outcome": {
                    "business_status": "BLOCKED",
                    "failure_layer": "NONE",
                    "error_code": COMMAND_REVIEW_PENDING_CODE,
                    "retryable": False,
                },
            },
        },
    ]
    fold = fold_events(events)
    completed = {c.declaration.call_id: c.completed for c in fold.calls}
    assert completed["call_a"] is not None
    assert completed["call_a"].error_code == COMMAND_REVIEW_PENDING_CODE
    # 恢复重算失败状态：合成码被跳过，不计入失败
    state = replay_failure_state(fold, max_identical_failures=3)
    assert state.identical_failures == {}
    assert state.no_progress is False


def test_pending_reviews_persisted_in_state_and_restored() -> None:
    """断点 D：pending_reviews 必须随 as_state 落库、由 checkpoint_of 读回。"""
    from types import SimpleNamespace

    from muad_agent_core.agent.continuation import RunnerCheckpoint
    from muad_agent_runtime.application.execution_checkpoint import checkpoint_of

    review_payload = {
        "tool_call_id": "call_a",
        "adjudication": "review",
        "tool_name": "execute",
        "prepared_args_hash": "h",
        "frozen_args": {"command": "bash /tmp/a.sh"},
        "final_command_hash": "fh",
        "reason": "risky",
        "review_outcome": "approved",
        "dispatched": False,
    }
    approved_hash = "sha256:" + "b" * 64
    checkpoint = RunnerCheckpoint(
        pending_reviews=(review_payload,), approved_command_hashes=(approved_hash,)
    )
    state = checkpoint.as_state()
    assert state["pending_reviews"] == [review_payload]
    assert state["approved_command_hashes"] == [approved_hash]

    # 用 fake row 验证 checkpoint_of 能读回 pending_reviews（含 review_outcome/tool_name）
    # 与已批准命令 identity（approved_command_hashes）。
    row = SimpleNamespace(
        checkpoint_schema_version=1,
        phase="BEFORE_MODEL",
        turns=0,
        tool_calls=0,
        input_tokens=0,
        output_tokens=0,
        consumed_event_seq=0,
        runner_state_json=state,
    )
    restored = checkpoint_of(row)
    assert len(restored.pending_reviews) == 1
    assert restored.pending_reviews[0]["tool_call_id"] == "call_a"
    assert restored.pending_reviews[0]["review_outcome"] == "approved"
    assert restored.pending_reviews[0]["tool_name"] == "execute"
    assert restored.approved_command_hashes == (approved_hash,)


@pytest.mark.asyncio
async def test_rejected_record_blocked_by_policy() -> None:
    """断点 C：rejected 记录进入 policy.rejected_reviews → 强制拦截（COMMAND_BLOCKED）。"""
    from types import SimpleNamespace

    from muad_agent_core.adjudication.policy import AdjudicationPolicy

    policy = AdjudicationPolicy(
        base_policy=None,  # type: ignore[arg-type]
        backend=None,  # type: ignore[arg-type]
        adjudicator_ref="test",
        resolve_definition=lambda _n: None,
        approved_reviews=frozenset(),
        rejected_reviews=frozenset({"call_rej"}),
    )

    call = SimpleNamespace(call_id="call_rej")
    decision = await policy(call)  # type: ignore[arg-type]
    assert decision.allowed is False
    assert decision.error_code == "COMMAND_BLOCKED"


@pytest.mark.asyncio
async def test_prepare_call_routes_approved_hash_to_direct_execution(monkeypatch) -> None:
    """已批准命令（相同 hash）再次出现时走直接执行；未批准仍走挂起审核。

    覆盖"批准后应直接执行、不再二次送审"的分流：`_prepare_call` 收到 ReviewRequired 时，
    若该命令 hash 已在本 Run 的 `approved_command_hashes` 中，转 `_execute_approved`；
    否则转 `_review_outcome` 正常挂起。
    """
    from types import SimpleNamespace

    from muad_agent_core.agent.runner import AgentRunner, _sha256_text
    from muad_agent_core.tools import ReviewRequired

    command = "bash /tmp/a.sh"
    prepared = SimpleNamespace(
        call_id="call_x", tool_name="execute", arguments={"command": command}
    )

    class _Pipe:
        def prepare(self, **_kw: object) -> object:
            return prepared

        async def prepare_execution(self, _prepared: object, **_kw: object) -> object:
            raise ReviewRequired(
                final_command_text=command, reason="risky", command_id="call_x"
            )

    runner = AgentRunner.__new__(AgentRunner)
    runner._tool_pipeline = _Pipe()  # type: ignore[assignment]
    runner._registry = SimpleNamespace(get=lambda _name: None)
    runner._dispatch_gate = lambda _state: None  # type: ignore[assignment]

    routed: dict[str, bool] = {}

    async def _fake_execute_approved(_state: object, _prepared: object) -> str:
        routed["exec"] = True
        return "EXEC"

    def _fake_review(_prepared: object, _review: object) -> str:
        routed["review"] = True
        return "REVIEW"

    monkeypatch.setattr(runner, "_execute_approved", _fake_execute_approved)
    monkeypatch.setattr(runner, "_review_outcome", _fake_review)

    call = SimpleNamespace(call_id="call_x", tool_name="execute", arguments={"command": command})

    # 已批准同一命令 → 直接执行
    approved_state = {"approved_command_hashes": {_sha256_text(command)}}
    assert await runner._prepare_call(approved_state, call) == "EXEC"  # type: ignore[arg-type]

    # 未批准（hash 不匹配）→ 正常挂起审核
    pending_state = {"approved_command_hashes": {_sha256_text("other command")}}
    assert await runner._prepare_call(pending_state, call) == "REVIEW"  # type: ignore[arg-type]
    assert routed == {"exec": True, "review": True}


def _review_runner(executed: list[ToolCall], hooks: HookPipeline | None = None) -> AgentRunner:
    async def handler(arguments: Mapping[str, object], *, call: ToolCall) -> ToolResult:
        executed.append(call)
        return ToolResult("ok")

    def review(call: PreparedToolCall) -> ToolPolicyDecision:
        raise ReviewRequired(call.call_id, str(call.arguments["command"]).strip(), "review")

    registry = ToolRegistry()
    registry.register(ToolDefinition(
        name="execute", description="test", input_schema={"type": "object"},
        effect=ToolEffect.EXTERNAL, handler=handler,
    ))
    return AgentRunner(
        provider=Mock(spec=ModelProvider),
        registry=registry,
        tool_pipeline=ToolExecutionPipeline(registry=registry, policy=review, hooks=hooks),
    )


def _state(runner: AgentRunner, checkpoint: RunnerCheckpoint) -> AgentRunState:
    return runner._initial_state(
        AgentRunRequest(model_id="test", instructions="test"), checkpoint, RunnerCallbacks(),
        None, effective_locale=None,
    )


async def _approve_inputs(runner: AgentRunner, args: dict[str, object]) -> AgentRunState:
    state = _state(runner, RunnerCheckpoint())
    first = await runner._prepare_call(state, PlannedToolCall("first", "execute", args))
    assert first.status == "PENDING_REVIEW" and first.review is not None
    assert first.review.prepared_args_hash == compute_args_hash(args)
    assert first.review.final_command_hash == command_hash(str(args["command"]).strip())
    approved = replace(first.review, review_outcome="approved").as_payload()
    resumed = _state(runner, RunnerCheckpoint(pending_reviews=(approved,)))
    replayed = await runner._resume_reviews(resumed)
    assert replayed["pending_reviews"] == []
    assert first.review.final_command_hash not in replayed["approved_command_hashes"]
    return _state(runner, runner._checkpoint(replayed))


@pytest.mark.asyncio
async def test_workspace_approval_follows_ordered_inputs_and_complete_arguments() -> None:
    executed: list[ToolCall] = []
    runner = _review_runner(executed)
    a, b, c = (str(uuid4()) for _ in range(3))
    plain = {"target": "workspace", "command": "python report.py\n"}
    args = {**plain, "attachment_ids": [a, b]}
    state = await _approve_inputs(runner, args)
    assert [call.call_id for call in executed] == ["first"]
    same = await runner._prepare_call(state, PlannedToolCall("same", "execute", args))
    assert same.status == "OK"
    changes = [
        plain,
        {**args, "attachment_ids": [a]},
        {**args, "attachment_ids": [a, b, c]},
        {**args, "attachment_ids": [a, c]},
        {**args, "attachment_ids": [b, a]},
        {**args, "platforms": ["platform"]},
        {**args, "cwd": "other"},
        {**args, "timeout_sec": 30},
        {**args, "command": "python report.py"},
        {**args, "command": "python other.py"},
    ]
    for index, changed in enumerate(changes):
        result = await runner._prepare_call(state, PlannedToolCall(f"new{index}", "execute", changed))
        assert result.status == "PENDING_REVIEW"
    assert [call.arguments for call in executed] == [args, args]
    state["approved_command_hashes"] = {command_hash(plain["command"].strip())}
    result = await runner._prepare_call(state, PlannedToolCall("added", "execute", args))
    assert result.status == "PENDING_REVIEW"
    assert len(executed) == 2


@pytest.mark.asyncio
async def test_incomplete_dispatch_fact_cannot_replay_or_grant_inputs() -> None:
    executed: list[ToolCall] = []
    runner = _review_runner(executed)
    attachment_id = str(uuid4())
    args = {"target": "workspace", "command": "python report.py", "attachment_ids": [attachment_id]}
    first = await runner._prepare_call(
        _state(runner, RunnerCheckpoint()), PlannedToolCall("first", "execute", args),
    )
    assert first.review is not None
    approved = replace(first.review, review_outcome="approved")
    missing = approved.as_payload()
    del missing["dispatched"]
    for record in (missing, {**missing, "dispatched": None}, {**missing, "dispatched": True}):
        state = _state(runner, RunnerCheckpoint(pending_reviews=(record,)))
        resumed = await runner._resume_reviews(state)
        assert not resumed["approved_command_hashes"]
    assert not executed
    blank = {**args, "command": "  \n"}
    assert attachment_id not in _review_subject("  \n", "execute", blank)
    assert replace(
        approved, frozen_args=blank, prepared_args_hash=compute_args_hash(blank),
        final_command_text="", final_command_hash=command_hash(""),
    ).approval_key() is None


@pytest.mark.asyncio
async def test_pre_execution_hook_cannot_change_inputs_after_approval() -> None:
    executed: list[ToolCall] = []
    hooks = HookPipeline()
    runner = _review_runner(executed, hooks)
    args = {"target": "workspace", "command": "python report.py", "attachment_ids": [str(uuid4())]}
    state = await _approve_inputs(runner, args)
    passes = 0

    async def change_on_second_pass(context: HookContext) -> HookContext | None:
        nonlocal passes
        passes += 1
        if passes == 1:
            return None
        changed = {**args, "attachment_ids": [str(uuid4())]}
        return replace(context, payload={**context.payload, "arguments": changed})

    hooks.register(HookEvent.PRE_TOOL_USE, change_on_second_pass)
    blocked = await runner._prepare_call(state, PlannedToolCall("changed", "execute", args))
    assert blocked.status == "BLOCKED"
    assert blocked.outcome.error_code == "COMMAND_BLOCKED"
    assert [call.call_id for call in executed] == ["first"]
