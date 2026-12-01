"""重放检查点事实推导：approved 未派发才重放；rejected 收终态；仍 review 继续等。"""

from __future__ import annotations

from muad_agent_runtime.application.adjudication import approved_call_ids, rejected_call_ids


def _review(call_id: str, outcome: str | None, *, dispatched: bool = False) -> dict:
    return {
        "tool_call_id": call_id,
        "adjudication": "review",
        "review_outcome": outcome,
        "dispatched": dispatched,
    }


def test_approved_undispatched_is_replayed() -> None:
    records = [_review("c1", "approved"), _review("c2", "approved", dispatched=True)]
    assert approved_call_ids(records) == frozenset({"c1"})


def test_rejected_is_not_replayed() -> None:
    records = [_review("c1", "rejected"), _review("c2", None)]
    assert approved_call_ids(records) == frozenset()
    assert rejected_call_ids(records) == frozenset({"c1"})


def test_still_review_keeps_waiting() -> None:
    records = [_review("c1", None)]
    assert approved_call_ids(records) == frozenset()
    assert rejected_call_ids(records) == frozenset()


def test_non_review_records_ignored() -> None:
    records = [{"tool_call_id": "c1", "adjudication": "allow", "review_outcome": "approved"}]
    assert approved_call_ids(records) == frozenset()


def test_missing_call_id_ignored() -> None:
    records = [{"adjudication": "review", "review_outcome": "approved"}]
    assert approved_call_ids(records) == frozenset()
