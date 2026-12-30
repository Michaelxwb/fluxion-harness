"""Reconcile persisted attempts before the host can dispatch any more work."""

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from itertools import batched
from math import isfinite
from uuid import UUID

from muad_contracts import ModelAttemptFact, ModelAttemptRef

from .attempts import ModelRetry
from .errors import ModelOutcomeUnknown

type AttemptEvent = tuple[str, Mapping[str, object]]
type Verify = Callable[[tuple[ModelAttemptRef, ...]], Awaitable[dict[UUID, ModelAttemptFact]]]


@dataclass(frozen=True, slots=True)
class ModelRecovery:
    retry: ModelRetry | None = None
    skip_summary: bool = False


@dataclass(slots=True)
class _Recorded:
    ref: ModelAttemptRef
    logical: UUID
    ordinal: int
    deferrals: int
    end: Mapping[str, object] | None = None
    business: bool = False
    superseded: bool = False

    @property
    def outcome(self) -> object:
        if self.end and self.end.get("settled") is True:
            return self.end.get("outcome")
        if self.end and self.end.get("outcome") in ("NOT_GRANTED", "DIRECT_SUCCEEDED"):
            return self.end["outcome"]
        return None

    def retry(self, fact: ModelAttemptFact | None) -> ModelRetry:
        confirmed = fact.outcome if fact else None
        if self.business or not (
            self.outcome == "NOT_GRANTED"
            or (confirmed == "NOT_SENT" and self.outcome in (None, "NOT_SENT"))
            or (confirmed == "FAILED" and self.outcome == "RATE_LIMITED")
        ):
            raise ModelOutcomeUnknown()
        delay = self.end.get("retry_after") if self.end else None
        if delay is not None and (
            isinstance(delay, bool) or not isinstance(delay, (int, float))
            or not isfinite(delay) or delay < 0
        ):
            raise ModelOutcomeUnknown()
        return ModelRetry(self.logical, self.ordinal, delay, self.deferrals)


def _consume_reply(records: dict[UUID, _Recorded], prior: object, ref: ModelAttemptRef) -> None:
    if not isinstance(prior, Mapping) or prior.get("decision") not in ("DISCARDED", "CONSUMED"):
        raise ModelOutcomeUnknown()
    row = records[UUID(str(prior["call_attempt_id"]))]
    if row.superseded or row.ref.model_id != ref.model_id:
        raise ModelOutcomeUnknown()
    if row.outcome not in (None, "SUCCEEDED", "DIRECT_SUCCEEDED"):
        raise ModelOutcomeUnknown()
    row.business = True


def _index(rows: Iterable[AttemptEvent]) -> dict[UUID, _Recorded]:
    records: dict[UUID, _Recorded] = {}
    latest: dict[UUID, _Recorded] = {}
    for kind, data in rows:
        if kind == "MODEL_CALL":
            kind = f"MODEL_CALL_{data.get('state')}"
        if kind == "ASSISTANT_TURN":
            if data.get("call_attempt_id") and data.get("tool_calls"):
                records[UUID(str(data["call_attempt_id"]))].business = True
            continue
        if kind not in ("MODEL_CALL_STARTED", "MODEL_CALL_COMPLETED"):
            raise ModelOutcomeUnknown()
        key = UUID(str(data["call_attempt_id"]))
        logical = UUID(str(data["logical_call_id"]))
        ordinal = data["attempt_no"]
        waits = data["deferrals"]
        if isinstance(waits, bool) or not isinstance(waits, int) or waits < 0:
            raise ModelOutcomeUnknown()
        if not isinstance(ordinal, int) or isinstance(ordinal, bool):
            raise ModelOutcomeUnknown()
        if kind == "MODEL_CALL_COMPLETED":
            row = records[key]
            if row.end or row.superseded or (row.logical, row.ordinal) != (logical, ordinal):
                raise ModelOutcomeUnknown()
            if waits < row.deferrals:
                raise ModelOutcomeUnknown()
            row.end, row.deferrals = data, waits
            continue
        previous = latest.get(logical)
        if key in records or ordinal != (previous.ordinal + 1 if previous else 1):
            raise ModelOutcomeUnknown()
        ref = ModelAttemptRef.model_validate({
            "call_attempt_id": key, "model_id": data["model_ref_id"], "deadline_at": data["deadline_at"],
        })
        if "previous_reply" in data:
            if previous or data["purpose"] != "MAIN":
                raise ModelOutcomeUnknown()
            _consume_reply(records, data["previous_reply"], ref)
        if previous:
            if previous.business or previous.ref.model_id != ref.model_id or waits < previous.deferrals:
                raise ModelOutcomeUnknown()
            previous.superseded = True
        records[key] = latest[logical] = _Recorded(ref, logical, ordinal, waits)
    return records


async def _reconcile(
    rows: list[AttemptEvent], verify: Verify, *, summary: bool, checkpoint: UUID | None,
) -> ModelRetry | None:
    try:
        records = _index(rows)
    except (ValueError, TypeError, KeyError) as exc:
        raise ModelOutcomeUnknown() from exc
    pending = []
    for key, row in records.items():
        row.business |= key == checkpoint
        if (row.outcome in ("SUCCEEDED", "DIRECT_SUCCEEDED")
                and (summary or row.business) and not row.superseded):
            continue
        if row.superseded and row.outcome in ("NOT_SENT", "NOT_GRANTED", "RATE_LIMITED"):
            continue
        pending.append(row)
    facts: dict[UUID, ModelAttemptFact] = {}
    for page in batched((row.ref for row in pending if row.outcome != "NOT_GRANTED"), 100):
        facts.update(await verify(page))
    retry = None
    for row in pending:
        fact = facts.get(row.ref.call_attempt_id)
        if fact and fact.outcome == "SUCCEEDED" and row.business and row.outcome in (None, "SUCCEEDED"):
            continue
        candidate = row.retry(fact)
        if not row.superseded:
            if retry or row is not next(reversed(records.values())):
                raise ModelOutcomeUnknown()
            retry = candidate
    return retry


async def recover_attempts(
    rows: Iterable[AttemptEvent], verify: Verify, *, checkpoint: UUID | None = None,
    verify_summary: Verify | None = None,
) -> ModelRecovery:
    main: list[AttemptEvent] = []
    summaries: list[AttemptEvent] = []
    for kind, data in rows:
        if kind == "ASSISTANT_TURN":
            main.append((kind, data))
        elif kind in ("MODEL_CALL", "MODEL_CALL_STARTED", "MODEL_CALL_COMPLETED"):
            if data.get("purpose") not in ("MAIN", "SUMMARY"):
                raise ModelOutcomeUnknown()
            (summaries if data["purpose"] == "SUMMARY" else main).append((kind, data))
    retry = await _reconcile(main, verify, summary=False, checkpoint=checkpoint)
    try:
        await _reconcile(summaries, verify_summary or verify, summary=True, checkpoint=None)
    except ModelOutcomeUnknown:
        return ModelRecovery(retry, skip_summary=True)
    return ModelRecovery(retry)
