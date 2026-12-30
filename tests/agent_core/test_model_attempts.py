"""Recovery decisions require both a bound settlement and a usable business fact."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from muad_agent_core.agent import AgentRunner, AgentRunRequest, AgentRunStatus
from muad_agent_core.agent.continuation import ExecutionEventBatch, RunnerCheckpoint, WaitDecision
from muad_agent_core.model.attempt_recovery import AttemptEvent, recover_attempts
from muad_agent_core.model.attempts import ModelAttempt
from muad_agent_core.model.errors import ModelOutcomeUnknown
from muad_agent_core.tools import ToolRegistry
from muad_contracts import ModelAttemptFact, ModelAttemptRef

from tests.kernel_adapter_contract import ScriptedModelProvider, text_reply

pytestmark = pytest.mark.unit

MODEL = uuid4()
DEADLINE = datetime.now(UTC) + timedelta(minutes=30)


class Evidence:
    def __init__(self, fact: ModelAttemptFact) -> None:
        self.fact = fact
        self.calls: list[tuple[ModelAttemptRef, ...]] = []

    async def __call__(self, refs: tuple[ModelAttemptRef, ...]) -> dict[UUID, ModelAttemptFact]:
        self.calls.append(refs)
        return {ref.call_attempt_id: self.fact for ref in refs}


@pytest.mark.parametrize("state", ["ACTIVE", "UNKNOWN", "UNVERIFIED", "SUCCEEDED", "FAILED"])
async def test_start_without_business_cannot_be_reissued(state: str) -> None:
    item = ModelAttempt()
    fact = {"state": state} if state not in ("SUCCEEDED", "FAILED") else {
        "state": "SETTLED", "outcome": state,
    }
    verify = Evidence(ModelAttemptFact.model_validate(fact))
    rows = [("MODEL_CALL_STARTED", item.started(MODEL, DEADLINE))]
    with pytest.raises(ModelOutcomeUnknown):
        await recover_attempts(rows, verify)
    assert len(verify.calls) == 1
    assert verify.calls[0][0].call_attempt_id == item.call_attempt_id


async def test_settled_not_sent_keeps_logical_identity_and_spent_attempts() -> None:
    first = ModelAttempt()
    verify = Evidence(ModelAttemptFact(state="SETTLED", outcome="NOT_SENT"))
    recovered = await recover_attempts([("MODEL_CALL_STARTED", first.started(MODEL, DEADLINE))], verify)
    assert recovered.retry is not None and recovered.retry.spent == 1
    assert recovered.retry.logical_call_id == first.logical_call_id


async def test_summary_uncertainty_is_isolated_from_main_and_closed_turn_needs_no_query() -> None:
    verify = Evidence(ModelAttemptFact(state="UNKNOWN"))
    summary, main = ModelAttempt(purpose="SUMMARY"), ModelAttempt()
    rows = [
        ("MODEL_CALL_STARTED", summary.started(MODEL, DEADLINE)),
        ("MODEL_CALL_STARTED", main.started(MODEL, DEADLINE)),
        ("MODEL_CALL_COMPLETED", {**main.completed(), "outcome": "SUCCEEDED", "settled": True}),
        ("ASSISTANT_TURN", {"call_attempt_id": str(main.call_attempt_id), "tool_calls": [{"id": "x"}]}),
    ]
    recovered = await recover_attempts(rows, verify)
    assert recovered.skip_summary and recovered.retry is None
    assert all(ref.call_attempt_id == summary.call_attempt_id for page in verify.calls for ref in page)
    assert not (await recover_attempts(rows[1:], verify)).skip_summary
    with pytest.raises(ModelOutcomeUnknown):
        await recover_attempts(rows[1:-1], verify)


async def test_lifecycle_end_alone_and_foreign_business_do_not_prove_completion() -> None:
    item = ModelAttempt()
    verify = Evidence(ModelAttemptFact(state="SETTLED", outcome="SUCCEEDED"))
    rows = [
        ("MODEL_CALL", {"state": "STARTED", **item.started(MODEL, DEADLINE)}),
        ("MODEL_CALL", {"state": "COMPLETED", **item.completed()}),
        ("ASSISTANT_TURN", {"call_attempt_id": str(uuid4()), "tool_calls": [{"id": "x"}]}),
    ]
    with pytest.raises(ModelOutcomeUnknown):
        await recover_attempts(rows, verify)


async def test_confirmed_refusal_consumed_once_and_retry_budget_survives_reclaim() -> None:
    one = ModelAttempt()
    one.confirm("RATE_LIMITED")
    one.retry_after = 2.5
    rows = [("MODEL_CALL_STARTED", one.started(MODEL, DEADLINE)), ("MODEL_CALL_COMPLETED", one.completed())]
    verify = Evidence(ModelAttemptFact(state="SETTLED", outcome="FAILED"))
    recovered = await recover_attempts(rows, verify)
    assert recovered.retry and recovered.retry.retry_after == 2.5 and recovered.retry.spent == 1
    two = ModelAttempt(one.logical_call_id, 2)
    rows.append(("MODEL_CALL_STARTED", two.started(MODEL, DEADLINE)))
    with pytest.raises(ModelOutcomeUnknown):
        await recover_attempts(rows, verify)
    verify.fact = ModelAttemptFact(state="SETTLED", outcome="NOT_SENT")
    retry = (await recover_attempts(rows, verify)).retry
    assert retry and retry.logical_call_id == one.logical_call_id and retry.spent == 2
    assert len(verify.calls[-1]) == 1
    rows.append(("MODEL_CALL_STARTED", two.started(MODEL, DEADLINE)))
    with pytest.raises(ModelOutcomeUnknown):
        await recover_attempts(rows, verify)


async def test_conflicting_settlement_does_not_authorize_replay() -> None:
    item = ModelAttempt()
    item.confirm("SUCCEEDED")
    verify = Evidence(ModelAttemptFact(state="SETTLED", outcome="NOT_SENT"))
    with pytest.raises(ModelOutcomeUnknown):
        await recover_attempts([
            ("MODEL_CALL_STARTED", item.started(MODEL, DEADLINE)),
            ("MODEL_CALL_COMPLETED", item.completed()),
        ], verify)


async def test_capacity_deferrals_count_towards_retry_after_recovery() -> None:
    item = ModelAttempt()
    start = item.started(MODEL, DEADLINE)
    item.deferrals = 2
    item.confirm("RATE_LIMITED")
    verify = Evidence(ModelAttemptFact(state="SETTLED", outcome="FAILED"))
    result = await recover_attempts(
        [("MODEL_CALL_STARTED", start), ("MODEL_CALL_COMPLETED", item.completed())], verify,
    )
    assert result.retry and result.retry.spent == 1 and result.retry.deferrals == 2


class _WaitingPort:
    def __init__(self) -> None:
        self.last = RunnerCheckpoint()

    async def drain_ready(self, cursor: int, limit: int) -> ExecutionEventBatch:
        return ExecutionEventBatch((), cursor)

    async def checkpoint(self, checkpoint: RunnerCheckpoint) -> None:
        self.last = checkpoint

    async def try_wait(self, checkpoint: RunnerCheckpoint, *, assistant_text: str) -> WaitDecision:
        self.last = checkpoint
        return WaitDecision.WAIT


@pytest.mark.parametrize("first", ["", "rejected", "intermediate"])
async def test_recover_after_discarded_reply_or_multiple_waits(first: str) -> None:
    async def verify_text(text: str) -> tuple[bool, str]:
        return text != "rejected", "try again"

    rows: list[AttemptEvent] = []

    async def start(attempt: ModelAttempt) -> None:
        rows.append(("MODEL_CALL_STARTED", attempt.started(MODEL, DEADLINE)))
        attempt.reserved = True
        attempt.confirm("SUCCEEDED")

    async def end(attempt: ModelAttempt) -> None:
        rows.append(("MODEL_CALL_COMPLETED", attempt.completed()))

    port = _WaitingPort()
    runner = AgentRunner(
        provider=ScriptedModelProvider([text_reply(first), text_reply("waiting")]),
        registry=ToolRegistry(), runtime_events=port,
        answer_verifier=verify_text, verification_max_attempts=2,
    )
    evidence = Evidence(ModelAttemptFact(state="SETTLED", outcome="SUCCEEDED"))
    for _ in range(2 if first == "intermediate" else 1):
        result = await runner.run(
            AgentRunRequest("test", "reply"), checkpoint=port.last,
            on_model_started=start, on_model_completed=end,
        )
        assert result.status == AgentRunStatus.WAITING_TOOL
        recovered = await recover_attempts(rows, evidence, checkpoint=port.last.call_attempt_id)
        assert recovered.retry is None and not evidence.calls
    assert len(rows) == 4
    assert rows[2][1]["previous_reply"] == {
        "call_attempt_id": rows[0][1]["call_attempt_id"],
        "decision": "CONSUMED" if first == "intermediate" else "DISCARDED",
    }
    with pytest.raises(ModelOutcomeUnknown):
        await recover_attempts(rows, evidence)  # Latest success still needs a checkpoint.


async def test_explicit_discard_never_supersedes_unverified_settlement() -> None:
    old = ModelAttempt()
    new = ModelAttempt(previous_reply=(old.call_attempt_id, "DISCARDED"))
    new.confirm("SUCCEEDED")
    rows = [
        ("MODEL_CALL_STARTED", old.started(MODEL, DEADLINE)),
        ("MODEL_CALL_COMPLETED", old.completed()),
        ("MODEL_CALL_STARTED", new.started(MODEL, DEADLINE)),
        ("MODEL_CALL_COMPLETED", new.completed()),
    ]
    verify = Evidence(ModelAttemptFact(state="UNKNOWN"))
    with pytest.raises(ModelOutcomeUnknown):
        await recover_attempts(rows, verify, checkpoint=new.call_attempt_id)
