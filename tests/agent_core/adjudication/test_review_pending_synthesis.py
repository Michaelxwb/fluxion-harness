"""转人工挂起完整性（方案甲）：为每条待审批命令补一条 canonical TOOL_CALL 合成结果。

review 挂起的语义是"已声明、故意不执行、无结果"，默认会让 checkpoint 的完整回合校验
(声明:结果 1:1) 抛 ValueError。修复在挂起前补一条"待审批"合成结果：status=BLOCKED、
error_code=COMMAND_REVIEW_PENDING、handler_entered=False；只写 canonical 事件、不写审计。
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from muad_agent_core.agent.recovery import (
    COMMAND_REVIEW_PENDING_CODE,
    DENIED_BEFORE_PREPARED_CODES,
    SYNTHETIC_OR_NOT_EXECUTED_CODES,
)
from muad_agent_runtime.application import human_question as hq_module
from muad_agent_runtime.application.human_question import HumanQuestion


class _FakeWriter:
    instances: list[_FakeWriter] = []

    def __init__(self, _session: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        _FakeWriter.instances.append(self)

    async def append(self, **kwargs: Any) -> int:
        self.calls.append(kwargs)
        return len(self.calls)


class _FakeSession:
    def add(self, _obj: Any) -> None:  # 合成结果不应经 session.add 写审计/其它行
        raise AssertionError("synthetic review-pending must not write extra rows")


def _make_service() -> HumanQuestion:
    return HumanQuestion(
        factory=object(),  # type: ignore[arg-type]
        identity=object(),  # type: ignore[arg-type]
        submission_id=uuid4(),
        memory=None,
    )


def _run_record(run_id, tenant_id: str, conversation_id) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(id=run_id, tenant_id=tenant_id, conversation_id=conversation_id)


def test_constant_is_wired_into_whitelists() -> None:
    assert COMMAND_REVIEW_PENDING_CODE == "COMMAND_REVIEW_PENDING"
    assert COMMAND_REVIEW_PENDING_CODE in DENIED_BEFORE_PREPARED_CODES
    assert COMMAND_REVIEW_PENDING_CODE in SYNTHETIC_OR_NOT_EXECUTED_CODES


@pytest.mark.asyncio
async def test_emits_one_synthetic_result_per_pending(monkeypatch) -> None:
    _FakeWriter.instances.clear()
    monkeypatch.setattr(hq_module, "EventWriter", _FakeWriter)

    run_id, conv_id = uuid4(), uuid4()
    run = _run_record(run_id, "t1", conv_id)
    progress = type(
        "P",
        (),
        {
            "pending_reviews": [
                {
                    "tool_call_id": "call_a",
                    "frozen_args": {"tool_name": "execute", "command": "bash /tmp/a.sh"},
                    "reason": "suspicious",
                },
                {
                    "tool_call_id": "call_b",
                    "frozen_args": {"tool_name": "execute", "command": "rm -rf /tmp/x"},
                    "reason": "destructive",
                },
            ]
        },
    )()

    service = _make_service()
    await service._emit_review_pending_events(_FakeSession(), run, progress)

    assert len(_FakeWriter.instances) == 1
    calls = _FakeWriter.instances[0].calls
    assert [c["payload"]["tool_call_id"] for c in calls] == ["call_a", "call_b"]

    for call in calls:
        assert call["event_type"] == "TOOL_CALL"
        assert call["run_id"] == run_id
        assert call["conversation_id"] == conv_id
        # 不作为 tool.completed 流事件推前端，避免 BLOCKED 被误渲染成执行失败
        assert call.get("stream_type") is None
        # 稳定 source_event_id 保证重复挂起同一命令幂等
        assert call.get("source_event_id") is not None
        payload = call["payload"]
        assert payload["state"] == "COMPLETED"
        assert payload["status"] == "BLOCKED"
        assert payload["handler_entered"] is False
        assert payload["tool_call_id"]
        assert payload["preview"]
        outcome = payload["outcome"]
        assert outcome["error_code"] == COMMAND_REVIEW_PENDING_CODE
        assert outcome["business_status"] == "BLOCKED"
        assert outcome["retryable"] is False


@pytest.mark.asyncio
async def test_skips_pending_without_tool_call_id(monkeypatch) -> None:
    _FakeWriter.instances.clear()
    monkeypatch.setattr(hq_module, "EventWriter", _FakeWriter)

    run = _run_record(uuid4(), "t1", uuid4())
    progress = type("P", (), {"pending_reviews": [{"frozen_args": {}}]})()

    service = _make_service()
    await service._emit_review_pending_events(_FakeSession(), run, progress)
    assert _FakeWriter.instances[0].calls == []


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

    from muad_agent_runtime.application.adjudication.policy import AdjudicationPolicy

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
