"""Narrow, ordered write evidence for recovery and retention."""

from uuid import UUID

import sqlalchemy as sa
from muad_agent_core.agent.recovery import SYNTHETIC_OR_NOT_EXECUTED_CODES, OpenWrites, prepared_fact
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.async_tools import ToolOperation
from ..infrastructure.models.runtime import CanonicalEvent as Event
from ..infrastructure.models.runtime import RunRecord, RunSubmission
from .run_submission import ENDPOINT_CREATE_RUN, SUBMISSION_CLOSED

type Owner = tuple[str, UUID]
VERIFIED_WRITES = "writes_verified"

HANDOFFS = ("TOOL_TASK_ACCEPTED", "BACKGROUND_RESULT")
TOOL_EVENTS = ("ASSISTANT_TURN", "TOOL_CALL_STARTED", "TOOL_CALL", *HANDOFFS)
_START_FIELDS = ("name", "source", "effect", "retry_safety", "write_targets", "write_operation_key")


def bound_operation() -> sa.ColumnElement[bool]:
    payload = Event.payload_json
    return sa.and_(
        Event.event_type.in_(HANDOFFS),
        ToolOperation.tenant_id == Event.tenant_id,
        ToolOperation.run_id == Event.run_id,
        ToolOperation.source_tool_call_id == payload["source_tool_call_id"].astext,
        sa.cast(ToolOperation.id, sa.String) == payload["operation_id"].astext,
        sa.cast(ToolOperation.task_id, sa.String) == payload["task_id"].astext,
        ToolOperation.is_deleted.is_(False),
    )


def history_bounds(run: RunRecord) -> sa.Subquery:
    """Only a completed create with a verified history and no outstanding dispatches can advance."""
    previous = (
        sa.select(RunRecord.id)
        .where(RunRecord.tenant_id == run.tenant_id, RunRecord.conversation_id == run.conversation_id,
               RunRecord.id != run.id, RunRecord.is_deleted.is_(False), RunRecord.status == "COMPLETED")
        .order_by(RunRecord.create_time.desc()).limit(1).scalar_subquery()
    )
    submission = RunSubmission
    sequence = sa.select(sa.func.max(submission.last_seq)).where(
        submission.run_id == previous, submission.tenant_id == run.tenant_id,
        submission.conversation_id == run.conversation_id, submission.status == SUBMISSION_CLOSED,
        submission.endpoint == ENDPOINT_CREATE_RUN, submission.is_deleted.is_(False),
        submission.terminal_result_json[VERIFIED_WRITES] == sa.func.to_jsonb(sa.true()),
    ).scalar_subquery()
    latest = (
        sa.select(Event.seq)
        .where(Event.tenant_id == run.tenant_id, Event.conversation_id == run.conversation_id,
               Event.run_id != run.id)
        .order_by(Event.seq.desc()).limit(1).scalar_subquery()
    )
    return sa.select(
        sa.func.coalesce(sequence, 0).label("verified"), sa.func.coalesce(latest, 0).label("latest"),
    ).subquery()


def dispatch_start(
    state: sa.ColumnElement[str] = Event.payload_json["state"].astext,
) -> sa.ColumnElement[bool]:
    return sa.or_(
        Event.event_type == "TOOL_CALL_STARTED",
        sa.and_(Event.event_type == "TOOL_CALL", state == "STARTED"),
    )


def _trusted_completion(
    result: sa.ColumnElement[dict[str, object]], entered: sa.ColumnElement[bool],
) -> sa.ColumnElement[bool]:
    outcome = sa.type_coerce(result, JSONB)
    sent = outcome["sent"]
    return sa.and_(
        sa.func.jsonb_typeof(outcome) == "object",
        outcome["stop_confirmed"].is_distinct_from(sa.func.to_jsonb(sa.false())),
        sa.or_(
            sa.and_(entered == sa.func.to_jsonb(sa.false()),
                    sent.is_distinct_from(sa.func.to_jsonb(sa.true()))),
            sa.and_(outcome["outcome_known"] == sa.func.to_jsonb(sa.true()),
                    sa.or_(entered == sa.func.to_jsonb(sa.true()), sent == sa.func.to_jsonb(sa.true()),
                           outcome["business_status"].astext == "SUCCEEDED")),
        )
    )


def _open_dispatches(scope: tuple[sa.ColumnElement[bool], ...], removing: set[UUID] | None) -> sa.Subquery:
    payload = Event.payload_json
    declared = Event.event_type == "ASSISTANT_TURN"
    fields = sa.func.jsonb_to_record(payload).table_valued(
        *(sa.column(field, sa.Text) for field in ("tool_call_id", "state", "name", "tool_name")),
        *(sa.column(field, JSONB) for field in ("tool_calls", "handler_entered", "outcome")),
    ).render_derived(with_types=True).lateral()
    data = fields.c
    calls = sa.case((sa.func.jsonb_typeof(data.tool_calls) == "array", data.tool_calls))
    # Bound the set-returning function by its actual cardinality, including multi-call turns.
    entries = sa.select(sa.func.jsonb_array_elements(calls, type_=JSONB).label("value")).correlate(
        fields
    ).limit(sa.func.jsonb_array_length(calls)).lateral()
    key = sa.case((declared, entries.c.value["id"].astext),
                  (Event.event_type.in_(HANDOFFS), ToolOperation.source_tool_call_id),
                  else_=data.tool_call_id)
    started = dispatch_start(data.state)
    first = sa.func.min(Event.seq).filter(started)
    completed = sa.and_(
        Event.event_type == "TOOL_CALL", data.state == "COMPLETED",
        sa.func.coalesce(data.outcome["error_code"].astext, "").not_in(SYNTHETIC_OR_NOT_EXECUTED_CODES),
    )
    name = sa.func.max(data.tool_name).filter(completed)
    accepted = sa.func.min(Event.seq).filter(ToolOperation.id.is_not(None)) > first
    verified = _trusted_completion(data.outcome, data.handler_entered)
    answered = sa.and_(
        sa.func.count().filter(completed) == 1,
        sa.func.min(Event.seq).filter(completed, verified) > first,
        sa.or_(name.is_(None), name == sa.func.max(data.name).filter(started)),
    )
    safe = sa.and_(
        sa.func.count().filter(started) == 1,
        sa.func.count().filter(declared) <= 1,
        sa.func.coalesce(sa.func.max(Event.seq).filter(declared), 0) < first,
        sa.or_(accepted, answered),
    )
    keep: sa.ColumnElement[bool] = safe.is_not(True)
    if removing is not None:
        keep = sa.or_(keep, sa.func.bool_or(Event.id.not_in(removing)).filter(started))
    return (sa.select(
        Event.tenant_id, Event.run_id, first.label("seq"), safe.label("closed"),
        sa.func.unnest(sa.func.array_agg(payload).filter(started), type_=JSONB).label("data"),
    ).select_from(Event).outerjoin(ToolOperation, bound_operation())
            .join(fields, sa.true()).outerjoin(entries, sa.true())
            .where(*scope, Event.is_deleted.is_(False), Event.event_type.in_(TOOL_EVENTS))
            .group_by(Event.tenant_id, Event.run_id, key)
            .having(first.is_not(None), keep).subquery())


async def read_writes(
    session: AsyncSession,
    *scope: sa.ColumnElement[bool],
    removing: set[UUID] | None = None,
) -> tuple[dict[Owner, OpenWrites], set[Owner]]:
    """Only open or ambiguous starts leave PostgreSQL. Retention also fences locked starts."""
    evidence = _open_dispatches(scope, removing).c
    fields = ("tool_call_id", *_START_FIELDS)
    payload = sa.type_coerce(sa.func.jsonb_build_object(
        *(v for name in fields for v in (name, evidence.data[name]))
    ), JSONB)
    query = (sa.select(evidence.tenant_id, evidence.run_id, evidence.closed, payload)
             .order_by(evidence.seq).execution_options(yield_per=512))
    owners: dict[Owner, OpenWrites] = {}
    retained: set[Owner] = set()
    rows = await session.stream(query)
    try:
        async for tenant_id, run_id, closed, data in rows.tuples():
            owner = tenant_id, run_id
            if closed:
                retained.add(owner)
            elif isinstance(key := data.get("tool_call_id"), str):
                if owner not in owners:
                    owners[owner] = OpenWrites()
                owners[owner].start(prepared_fact(key, data))
    finally:
        await rows.close()
    return owners, retained
