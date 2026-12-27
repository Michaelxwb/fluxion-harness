"""Recovery decisions require both a bound settlement and a usable business fact."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from muad_agent_core.model.attempt_recovery import recover_attempts
from muad_agent_core.model.attempts import ModelAttempt
from muad_agent_core.model.errors import ModelOutcomeUnknown
from muad_contracts import ModelAttemptFact, ModelAttemptRef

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
