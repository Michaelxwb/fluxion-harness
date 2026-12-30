"""Restore typed execution counters and event input from the frozen Run source."""

from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import replace
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from muad_agent_core.adjudication.policy import valid_workspace_review, workspace_review_digest
from muad_agent_core.agent import recovery
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.agent.failure import FailureSignal, record_unverified_write, update_failure_state
from muad_agent_core.agent.recovery import (
    SYNTHETIC_OR_NOT_EXECUTED_CODES,
    replay_failure_state,
)
from muad_agent_core.agent.termination import (
    FailureState,
    artifact_refs_from_payload,
    registration_failures_from_payload,
    required_artifact_count,
)
from muad_agent_core.model.attempt_recovery import recover_attempts
from muad_agent_core.model.errors import ModelOutcomeUnknown
from muad_agent_core.tools.outcome import (
    FAILURE_STATUSES,
    BusinessStatus,
    DeliveryFact,
)
from muad_contracts import AsyncToolPolicy, ModelAttemptFact, ModelAttemptRef
from muad_contracts.model_pool import RunCallOwner
from muad_logging import get_logger
from muad_logging.redaction import redact_text
from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactory
from ..infrastructure.models.async_tools import RunContinuation, ToolOperation
from ..infrastructure.models.runtime import CanonicalEvent, RunInterrupt, RunRecord
from ..infrastructure.runtime_snapshot_store import RuntimeSnapshotStore, RuntimeSnapshotUnavailable
from ..metrics import CONTEXT_COMPACTION_METRIC, record_outcome
from .adjudication.card import COMMAND_REVIEW_INTERRUPT
from .adjudication.replay import APPROVED, REJECTED
from .async_tools.continuation_service import CONSUMABLE_TYPES, ExecutionIdentity, current_execution_lifecycle
from .async_tools.event_port import DurableRuntimeEventPort
from .context_builder import SkillExchangeEvent, SkillRecovery, active_skill_loads
from .dispatch_history import HANDOFFS, bound_operation, history_bounds, read_writes
from .memory_injection_log import MEMORY_INJECTED_EVENT
from .model_capacity_service import ModelControlService
from .task_family import first_skill_family

#: RunInterrupt 中"已人工答复"的状态；仅此状态可推出 review_outcome。
_INTERRUPT_RESOLVED = "RESOLVED"


def _review_outcome(
    record: Mapping[str, object], interrupt: RunInterrupt | None,
) -> str | None:
    digest = workspace_review_digest(record.get("tool_name"), record.get("frozen_args"))
    if interrupt is None:
        # 未找到人工裁决时，不能直接信任检查点里残留的带件批准。
        return REJECTED if digest and record.get("review_outcome") == APPROVED else None
    resolution = interrupt.resolution_json or {}
    if str(resolution.get("input", "")).strip().lower() != "approve":
        return REJECTED
    proposal = interrupt.proposal_json if isinstance(interrupt.proposal_json, Mapping) else {}
    if digest is None and "workspace_inputs_hash" not in proposal:
        return APPROVED
    # 两端均检查，原来有附件而重放时全部被移除也必须拒绝。
    if (
        digest is None
        or digest != proposal.get("workspace_inputs_hash")
        or record.get("tool_call_id") != proposal.get("tool_call_id")
        or record.get("final_command_text") != proposal.get("command")
        or not valid_workspace_review(record)
    ):
        return REJECTED
    return APPROVED


async def _synthesize_review_outcomes(
    session: AsyncSession, run: RunRecord, pending_reviews: tuple[dict[str, Any], ...]
) -> tuple[dict[str, Any], ...]:
    """用已 RESOLVED 的 COMMAND_REVIEW 中断回填每条待确认命令的 review_outcome。

    checkpoint 记录本身只存"已准备未派发"事实，人工裁决落在 RunInterrupt.resolution_json。
    policy 的 approved_reviews 依赖 review_outcome，故恢复时按 tool_call_id 关联合成：
    resolution_json.input=="approve" → approved，其余 → rejected。CANCELLED/EXPIRED/无受理
    一律不写 outcome（保持"继续等/不放行"），确保超时与未答复命令绝不误放行。
    """
    if not pending_reviews:
        return pending_reviews
    rows = (
        await session.scalars(
            select(RunInterrupt).where(
                RunInterrupt.run_id == run.id,
                RunInterrupt.tenant_id == run.tenant_id,
                RunInterrupt.interrupt_type == COMMAND_REVIEW_INTERRUPT,
                RunInterrupt.status == _INTERRUPT_RESOLVED,
                RunInterrupt.is_deleted.is_(False),
            )
        )
    ).all()
    by_call: dict[str, RunInterrupt] = {}
    for row in rows:
        resolution = row.resolution_json if isinstance(row.resolution_json, Mapping) else {}
        call_id = resolution.get("tool_call_id")
        if isinstance(call_id, str) and call_id:
            by_call[call_id] = row
    merged: list[dict[str, Any]] = []
    for record in pending_reviews:
        call_id = record.get("tool_call_id")
        outcome = _review_outcome(record, by_call.get(call_id) if isinstance(call_id, str) else None)
        if outcome is not None:
            merged.append({**record, "review_outcome": outcome})
        else:
            merged.append(record)
    return tuple(merged)


def _checkpoint_values(
    schema_version: int,
    phase: str,
    turns: int,
    tool_calls: int,
    input_tokens: int | None,
    output_tokens: int | None,
    consumed_event_seq: int,
) -> RunnerCheckpoint:
    if schema_version != 1 or phase != "BEFORE_MODEL":
        raise ValueError("unsupported continuation checkpoint")
    return RunnerCheckpoint(
        turns, tool_calls, input_tokens, output_tokens, consumed_event_seq
    )


def _with_review_state(checkpoint: RunnerCheckpoint, raw: object) -> RunnerCheckpoint:
    """从 continuation 的 `runner_state_json` 读回审核断点：待确认命令与已批准命令哈希。"""
    state = raw if isinstance(raw, Mapping) else {}
    raw_reviews = state.get("pending_reviews")
    pending_reviews: tuple[dict[str, Any], ...] = (
        tuple(dict(item) for item in raw_reviews if isinstance(item, Mapping))
        if isinstance(raw_reviews, list)
        else ()
    )
    raw_hashes = state.get("approved_command_hashes")
    approved_hashes: tuple[str, ...] = (
        tuple(hash_ for hash_ in raw_hashes if isinstance(hash_, str) and hash_)
        if isinstance(raw_hashes, list)
        else ()
    )
    return replace(
        checkpoint,
        call_attempt_id=UUID(str(state["call_attempt_id"])) if state.get("call_attempt_id") else None,
        pending_reviews=pending_reviews,
        approved_command_hashes=approved_hashes,
    )


def checkpoint_of(row: RunContinuation | None) -> RunnerCheckpoint:
    if row is None:
        return RunnerCheckpoint()
    checkpoint = _checkpoint_values(
        row.checkpoint_schema_version,
        row.phase,
        row.turns,
        row.tool_calls,
        row.input_tokens,
        row.output_tokens,
        row.consumed_event_seq,
    )
    return _with_review_state(checkpoint, row.runner_state_json)


def _window_failure(item: Mapping[str, object], outcome: Mapping[str, Any]) -> FailureSignal:
    return FailureSignal(
        tool=str(item["tool_name"]),
        tool_call_id=str(item["tool_call_id"]),
        business_status=str(outcome["business_status"]),
        failure_layer=str(outcome.get("failure_layer", "NONE")),
        error_code=outcome.get("error_code"),
        message=redact_text(str(outcome.get("error_message") or ""))[:1024],
        exit_code=outcome.get("exit_code"),
        evidence_preview=redact_text(str(outcome.get("evidence_preview") or "")),
        artifact_refs=artifact_refs_from_payload(outcome.get("artifact_refs")),
        required_count=required_artifact_count(outcome.get("required_count")),
        all_required_registered=outcome.get("all_required_registered") is True,
        registration_failures=registration_failures_from_payload(outcome.get("registration_failures")),
        delivery_fact=DeliveryFact.from_payload(outcome.get("delivery_fact")),
    )


def _recover_window_limit(
    checkpoint: RunnerCheckpoint, completed: Sequence[Mapping[str, Any]], *, text: str,
) -> RunnerCheckpoint:
    facts = [
        (item, outcome)
        for item in completed
        if isinstance(outcome := item.get("outcome"), Mapping)
    ]
    if not any(
        outcome.get("business_status") == BusinessStatus.RATE_LIMITED
        and outcome.get("error_code") == "LOCAL_RATE_LIMITED"
        for _, outcome in facts
    ):
        return checkpoint

    failure = FailureState.from_payload(checkpoint.failure_state)
    for item, outcome in facts:
        if (
            outcome.get("business_status") in FAILURE_STATUSES
            and outcome.get("retryable") is not True
            and outcome.get("error_code") not in SYNTHETIC_OR_NOT_EXECUTED_CODES
        ):
            failure = update_failure_state(
                failure,
                _window_failure(item, outcome),
                max_identical_failures=1,
            )
            continue
        delivery_fact = DeliveryFact.from_payload(outcome.get("delivery_fact"))
        if delivery_fact is not None:
            failure = update_failure_state(
                failure,
                FailureSignal(
                    tool=str(item.get("tool_name") or ""),
                    tool_call_id=str(item.get("tool_call_id") or ""),
                    business_status=str(outcome.get("business_status") or "NOT_APPLICABLE"),
                    failure_layer=str(outcome.get("failure_layer") or "NONE"),
                    error_code=outcome.get("error_code"),
                    delivery_fact=delivery_fact,
                ),
                max_identical_failures=1,
            )
    return replace(
        checkpoint, recovered_window_limit=True, recovered_window_text=text,
        failure_state=failure.as_payload(),
    )


type _ReplayRow = tuple[str, dict[str, JsonValue], UUID, int, UUID | None]


async def _replay_rows(
    session: AsyncSession, run: RunRecord, previous_attribution: dict[str, object] | None,
) -> Sequence[_ReplayRow]:
    """One ordered projection for this execution segment, independent of history trimming."""
    event = CanonicalEvent
    rows = await session.execute(
        select(event.event_type, event.payload_json, event.id, event.seq, event.artifact_id)
        .outerjoin(ToolOperation, bound_operation())
        .where(
            sa.or_(event.event_type.not_in(HANDOFFS), ToolOperation.id.is_not(None)),
            event.tenant_id == run.tenant_id,
            event.conversation_id == run.conversation_id,
            event.run_id == run.id,
            event.is_deleted == sa.false(),
            event.event_type.in_((
                "MODEL_CALL_STARTED", "MODEL_CALL_COMPLETED",
                "ASSISTANT_TURN", "TOOL_CALL_STARTED", "TOOL_CALL", *CONSUMABLE_TYPES, MEMORY_INJECTED_EVENT,
            )),
        )
        .order_by(event.seq)
    )
    # Attribution belongs to this Run, never to the replayed tool or model input.
    replay: list[_ReplayRow] = []
    latest = None
    for row in rows.tuples():
        if row[0] == MEMORY_INJECTED_EVENT:
            latest = row[1]
        elif row[0] == "TOOL_CALL_STARTED":
            replay.append(("TOOL_CALL", {**row[1], "state": "STARTED"}, row[2], row[3], row[4]))
        else:
            replay.append(row)
    if previous_attribution is not None and isinstance(latest, Mapping):
        previous_attribution.update(latest)
    return replay


def _latest_completed_tools(
    rows: Sequence[_ReplayRow], delayed: dict[UUID, dict[str, JsonValue]] | None, watermark: int,
) -> tuple[str, list[dict[str, JsonValue]]]:
    text: list[str] = []
    last_turn = -1
    for index, (kind, payload, _, _, _) in enumerate(rows):
        if kind == "ASSISTANT_TURN":
            text.append(str(payload.get("text") or ""))
            last_turn = index
    if last_turn < 0:
        return "", []
    current: dict[str, _ReplayRow] = {}
    for row in rows[last_turn + 1:]:
        kind, payload, _, _, _ = row
        key = payload.get("tool_call_id")
        if kind != "TOOL_CALL" or not isinstance(key, str):
            continue
        if payload.get("state") == "STARTED":
            current.pop(key, None)
        elif payload.get("state") == "COMPLETED" and not recovery.synthetic_result(payload):
            current.setdefault(key, row)
    declared = rows[last_turn][1].get("tool_calls")
    keys = [c.get("id") for c in declared if isinstance(c, dict)] if isinstance(declared, list) else []
    counts = Counter(k for k in keys if isinstance(k, str))
    known = [current[k] for k, n in counts.items() if n == 1 and k in current]
    completed = [row[1] for row in known]
    if delayed is not None and any(r[1].get("local_skill") and r[3] > watermark for r in known):
        for _, payload, event_id, _, artifact in known:
            if artifact is None and isinstance(payload.get("content"), str):
                delayed[event_id] = payload
    return "".join(text), completed


def _skill_exchange_events(
    rows: Sequence[_ReplayRow], run: RunRecord, loads: Mapping[str, tuple[str, str]],
) -> Iterator[SkillExchangeEvent]:
    """Retain entire active Skill turns, including late sibling results until an ID is reused."""
    active = {call_id for call_id, _ in loads.values()}
    pending: set[str] = set()
    for kind, payload, event_id, seq, artifact in rows:
        if kind == "ASSISTANT_TURN":
            calls = payload.get("tool_calls")
            if not isinstance(calls, list):
                continue
            declared = {
                key for call in calls if isinstance(call, dict) and isinstance(key := call.get("id"), str)
            }
            pending.difference_update(declared)
            if active.isdisjoint(declared):
                continue
            pending.update(declared)
        elif kind == "TOOL_CALL":
            key = payload.get("tool_call_id")
            if not isinstance(key, str) or key not in pending:
                continue
        else:
            continue
        yield SkillExchangeEvent(
            run.tenant_id, run.conversation_id, run.id, event_id, seq, kind, payload, artifact,
        )


def _replay_state(
    rows: Sequence[_ReplayRow], run: RunRecord, policy: Mapping[str, object],
    skills: SkillRecovery | None,
) -> tuple[FailureState, recovery.RecoveryFold]:
    events = [{"event_type": kind, "payload": payload} for kind, payload, _, _, _ in rows]
    fold = recovery.fold_events(events)
    if skills is not None:
        # A parallel turn may complete out of declaration order. Use canonical sequence order.
        skills.first_family = first_skill_family(events)
        skills.loads = active_skill_loads(fold)
        if skills.loads:
            skills.events = tuple(_skill_exchange_events(rows, run, skills.loads))
    raw_limit = policy.get("max_identical_failures")
    limit = raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 2
    state = replay_failure_state(fold, max_identical_failures=limit)
    return state, fold


async def _inherit_unverified_writes(
    session: AsyncSession, run: RunRecord, state: FailureState, after: int,
) -> FailureState:
    owners, _ = await read_writes(
        session, CanonicalEvent.tenant_id == run.tenant_id,
        CanonicalEvent.conversation_id == run.conversation_id, CanonicalEvent.run_id != run.id,
        CanonicalEvent.seq > after,
    )
    for writes in owners.values():
        for prepared in writes.unresolved():
            state = record_unverified_write(
                state, prepared.write_targets, prepared.write_operation_key,
                fallback_target=f"tool:{prepared.tool_name or 'unknown'}", retry_safety=prepared.retry_safety,
            )
    return state


async def _load_progress(
    session: AsyncSession, run: RunRecord,
) -> tuple[RunnerCheckpoint, int, int | None]:
    bounds = history_bounds(run)
    saved = (await session.execute(
        select(
            RunContinuation.checkpoint_schema_version,
            RunContinuation.phase,
            RunContinuation.turns,
            RunContinuation.tool_calls,
            RunContinuation.input_tokens,
            RunContinuation.output_tokens,
            RunContinuation.consumed_event_seq,
            RunContinuation.runner_state_json,
            RunContinuation.context_upto_seq,
            bounds.c.verified, bounds.c.latest,
        ).select_from(bounds).outerjoin(RunContinuation, sa.and_(
            RunContinuation.run_id == run.id,
            RunContinuation.tenant_id == run.tenant_id,
            RunContinuation.is_deleted == sa.false(),
        ))
    )).one()
    after = saved.verified if saved.latest > saved.verified else None
    if saved.checkpoint_schema_version is None:
        return RunnerCheckpoint(), 0, after
    checkpoint = _checkpoint_values(
        saved.checkpoint_schema_version, saved.phase, saved.turns, saved.tool_calls,
        saved.input_tokens, saved.output_tokens, saved.consumed_event_seq,
    )
    checkpoint = _with_review_state(checkpoint, saved.runner_state_json)
    if checkpoint.pending_reviews:
        checkpoint = replace(
            checkpoint,
            pending_reviews=await _synthesize_review_outcomes(session, run, checkpoint.pending_reviews),
        )
    return checkpoint, saved.context_upto_seq, after


async def _load_policy(session: AsyncSession, snapshot_id: UUID, tenant_id: str) -> Mapping[str, object]:
    try:
        row = await RuntimeSnapshotStore(session).load_columns(snapshot_id, tenant_id, ("policy_json",))
    except RuntimeSnapshotUnavailable as exc:
        raise RuntimeSnapshotUnavailable("checkpoint snapshot unavailable") from exc
    if row is None or not isinstance(row["policy_json"], Mapping):
        raise RuntimeSnapshotUnavailable("checkpoint snapshot unavailable")
    return row["policy_json"]


async def _reconcile_model(
    session: AsyncSession, factory: SessionFactory, run: RunRecord, checkpoint: RunnerCheckpoint,
    rows: Sequence[_ReplayRow],
) -> RunnerCheckpoint:
    async def verify(refs: tuple[ModelAttemptRef, ...]) -> dict[UUID, ModelAttemptFact]:
        try:
            return await ModelControlService(lambda: factory).verify_attempts(
                tenant_id=run.tenant_id, owner=RunCallOwner(run_id=run.id),
                attempts=refs, read_session=session,
            )
        except SQLAlchemyError as exc:
            raise ModelOutcomeUnknown() from exc

    async def verify_summary(refs: tuple[ModelAttemptRef, ...]) -> dict[UUID, ModelAttemptFact]:
        # A failed optional query must leave the surrounding history read usable.
        async with session.begin_nested():
            return await verify(refs)

    result = await recover_attempts(
        ((row[0], row[1]) for row in rows), verify, checkpoint=checkpoint.call_attempt_id,
        verify_summary=verify_summary,
    )
    if result.skip_summary:
        get_logger(__name__).warning("run_summary_outcome_unknown", extra={"run_id": str(run.id)})
        record_outcome(CONTEXT_COMPACTION_METRIC, "FAILED", {"layer": "summary"})
    return replace(checkpoint, model_retry=result.retry, skip_summary=result.skip_summary)


async def execution_checkpoint(
    factory: SessionFactory, run: RunRecord, *, delayed: dict[UUID, dict[str, JsonValue]] | None = None,
    policy_json: Mapping[str, object] | None = None, skills: SkillRecovery | None = None,
    read_session: AsyncSession | None = None, previous_attribution: dict[str, object] | None = None,
) -> tuple[RunnerCheckpoint, DurableRuntimeEventPort, AsyncToolPolicy]:
    """Reuse only the policy already read from this Run's tenant-checked frozen snapshot."""
    if run.snapshot_id is None:
        raise RuntimeSnapshotUnavailable("checkpoint requires a frozen snapshot")
    if delayed is not None:
        delayed.clear()
    if previous_attribution is not None:
        previous_attribution.clear()
    if skills is not None:
        skills.loads.clear()
        skills.events = ()
        skills.first_family = None
    async with (nullcontext(read_session) if read_session is not None else factory()) as session:
        checkpoint, watermark, after = await _load_progress(session, run)
        if policy_json is None:
            policy_json = await _load_policy(session, run.snapshot_id, run.tenant_id)
        rows = await _replay_rows(session, run, previous_attribution) if run.execution_epoch > 1 else ()
        state = FailureState()
        if rows:
            checkpoint = await _reconcile_model(session, factory, run, checkpoint, rows)
            state, fold = _replay_state(rows, run, policy_json, skills)
            seen = frozenset(call.declaration.call_id for call in fold.calls)
            dispatched = {call.declaration.call_id for call in fold.calls if call.prepared}
            checkpoint = replace(
                checkpoint, used_call_ids=seen, turns=max(checkpoint.turns, len(fold.turns)),
                tool_calls=max(checkpoint.tool_calls, fold.attempts),
                pending_reviews=tuple(r for r in checkpoint.pending_reviews
                                      if r.get("tool_call_id") not in dispatched),
            )
        if after is not None:
            state = await _inherit_unverified_writes(session, run, state, after)
        if lifecycle := current_execution_lifecycle():
            clear = not state.unknown_write_targets and not state.unknown_write_operations
            lifecycle.dispatches = recovery.OpenWrites() if clear and run.execution_epoch == 1 else None
        checkpoint = replace(checkpoint, failure_state=state.as_payload())
        if rows:
            text, completed = _latest_completed_tools(rows, delayed, watermark)
            checkpoint = _recover_window_limit(checkpoint, completed, text=text)
    policy = AsyncToolPolicy.model_validate(policy_json.get("async_tools", {}))
    return (
        checkpoint,
        DurableRuntimeEventPort(factory, ExecutionIdentity.of(run)),
        policy,
    )
