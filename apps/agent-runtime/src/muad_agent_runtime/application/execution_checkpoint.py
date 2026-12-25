"""Restore typed execution counters and event input from the frozen Run source."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from muad_agent_core.agent.continuation import RunnerCheckpoint
from muad_agent_core.agent.failure import FailureSignal, record_unverified_write, update_failure_state
from muad_agent_core.agent.recovery import (
    COMMAND_REVIEW_PENDING_CODE,
    SYNTHETIC_OR_NOT_EXECUTED_CODES,
    fold_events,
    prepared_fact,
    replay_failure_state,
)
from muad_agent_core.agent.termination import FailureState
from muad_agent_core.tools.outcome import (
    FAILURE_STATUSES,
    BusinessStatus,
    DeliveryFact,
    FailureArtifactRef,
)
from muad_contracts import AsyncToolPolicy
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..infrastructure.db import SessionFactory
from ..infrastructure.models.async_tools import RunContinuation
from ..infrastructure.models.runtime import CanonicalEvent, RunInterrupt, RunRecord
from ..infrastructure.runtime_snapshot_store import RuntimeSnapshotStore, RuntimeSnapshotUnavailable
from .adjudication.card import COMMAND_REVIEW_INTERRUPT
from .adjudication.replay import APPROVED, REJECTED
from .async_tools.continuation_service import ExecutionIdentity
from .async_tools.event_port import DurableRuntimeEventPort

#: RunInterrupt 中"已人工答复"的状态；仅此状态可推出 review_outcome。
_INTERRUPT_RESOLVED = "RESOLVED"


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
    decision_by_call: dict[str, str] = {}
    for row in rows:
        resolution = row.resolution_json if isinstance(row.resolution_json, Mapping) else {}
        call_id = resolution.get("tool_call_id")
        raw = str(resolution.get("input", "")).strip().lower()
        if not isinstance(call_id, str) or not call_id:
            continue
        decision_by_call[call_id] = APPROVED if raw == "approve" else REJECTED
    if not decision_by_call:
        return pending_reviews
    merged: list[dict[str, Any]] = []
    for record in pending_reviews:
        call_id = record.get("tool_call_id")
        outcome = decision_by_call.get(call_id) if isinstance(call_id, str) else None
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
                FailureSignal(
                    tool=str(item["tool_name"]),
                    tool_call_id=str(item["tool_call_id"]),
                    business_status=str(outcome["business_status"]),
                    failure_layer=str(outcome.get("failure_layer", "NONE")),
                    error_code=outcome.get("error_code"),
                    message=str(outcome.get("error_message") or "")[:1024],
                    exit_code=outcome.get("exit_code"),
                    evidence_preview=str(outcome.get("evidence_preview") or ""),
                    artifact_refs=_artifact_refs(outcome.get("artifact_refs")),
                    required_count=(
                        outcome["required_count"]
                        if isinstance(outcome.get("required_count"), int)
                        and not isinstance(outcome.get("required_count"), bool)
                        and outcome["required_count"] >= 0
                        else 0
                    ),
                    all_required_registered=(
                        outcome.get("all_required_registered") is True
                    ),
                    registration_failures=_registration_failures(
                        outcome.get("registration_failures")
                    ),
                    delivery_fact=DeliveryFact.from_payload(outcome.get("delivery_fact")),
                ),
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


def _artifact_refs(raw: object) -> tuple[FailureArtifactRef, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(
        ref for entry in raw if (ref := FailureArtifactRef.from_payload(entry)) is not None
    )


def _registration_failures(raw: object) -> tuple[dict[str, str], ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    failures: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        relative_path, error_code = entry.get("relative_path"), entry.get("error_code")
        if isinstance(relative_path, str) and isinstance(error_code, str):
            failures.append(
                {"relative_path": relative_path[:512], "error_code": error_code[:128]}
            )
    return tuple(failures)


async def _latest_completed_tools(
    session: AsyncSession, run: RunRecord,
    delayed: dict[UUID, dict[str, Any]] | None, watermark: int,
) -> tuple[str, list[dict[str, Any]]]:
    event = CanonicalEvent
    scope = (
        event.tenant_id == run.tenant_id,
        event.conversation_id == run.conversation_id,
        event.run_id == run.id,
        ((event.is_deleted) == sa.false()),
    )
    last_turn = select(func.max(event.seq)).where(*scope, event.event_type == "ASSISTANT_TURN")
    rows = await session.execute(
        select(event.event_type, event.payload_json, event.id, event.seq, event.artifact_id)
        .where(
            *scope,
            or_(event.event_type == "ASSISTANT_TURN",
                and_(event.event_type == "TOOL_CALL", event.seq > last_turn.scalar_subquery())),
        )
        .order_by(event.seq)
    )
    text: list[str] = []
    completed: list[dict[str, Any]] = []
    current: dict[str, tuple[UUID, dict[str, Any]]] = {}
    declared: list[str] = []
    waiting = False
    for kind, payload, event_id, seq, artifact in rows:
        if not payload:
            continue
        if kind == "ASSISTANT_TURN":
            text.append(str(payload.get("text") or ""))
            declared = [call["id"] for call in payload.get("tool_calls", [])
                        if isinstance(call, dict) and isinstance(call.get("id"), str)]
        elif payload.get("state") == "COMPLETED":
            completed.append(payload)
            if payload.get("local_skill") and seq > watermark:
                waiting = True
            outcome = payload.get("outcome")
            if isinstance(outcome, Mapping) and outcome.get("error_code") == COMMAND_REVIEW_PENDING_CODE:
                continue
            if artifact is None and isinstance(payload.get("content"), str):
                key = payload.get("tool_call_id")
                if isinstance(key, str):
                    current.setdefault(key, (event_id, payload))
    if waiting and delayed is not None:
        delayed.update(current[key] for key in declared if key in current)
    return "".join(text), completed


async def _replay_state(
    session: AsyncSession, run: RunRecord, policy: Mapping[str, Any],
) -> FailureState:
    rows = await session.execute(
        select(CanonicalEvent.event_type, CanonicalEvent.payload_json)
        .where(
            CanonicalEvent.tenant_id == run.tenant_id,
            CanonicalEvent.conversation_id == run.conversation_id,
            CanonicalEvent.run_id == run.id,
            ((CanonicalEvent.is_deleted) == sa.false()),
            CanonicalEvent.event_type.in_(
                [
                    "ASSISTANT_TURN",
                    "TOOL_CALL",
                    "TOOL_TASK_ACCEPTED",
                    "BACKGROUND_RESULT",
                    "TOOL_SUBMISSION_FAILED",
                ]
            ),
        )
        .order_by(CanonicalEvent.seq)
    )
    fold = fold_events([{"event_type": kind, "payload": payload} for kind, payload in rows])
    raw_limit = policy.get("max_identical_failures")
    limit = raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 2
    return replay_failure_state(fold, max_identical_failures=limit)


async def _inherit_unverified_writes(
    session: AsyncSession, run: RunRecord, state: FailureState,
) -> FailureState:
    event, done = CanonicalEvent, aliased(CanonicalEvent)
    outcome = done.payload_json["outcome"]
    prior_completed_safely = (
        select(done.id)
        .where(
            done.tenant_id == event.tenant_id,
            done.conversation_id == event.conversation_id,
            done.run_id == event.run_id,
            done.event_type == "TOOL_CALL",
            ((done.is_deleted) == sa.false()),
            done.payload_json["state"].as_string() == "COMPLETED",
            done.payload_json["tool_call_id"].as_string() == event.payload_json["tool_call_id"].as_string(),
            done.seq > event.seq,
            or_(
                done.payload_json["handler_entered"].as_boolean() == sa.false(),
                and_(
                    outcome["outcome_known"].as_boolean() == sa.true(),
                    or_(
                        done.payload_json["handler_entered"].as_boolean() == sa.true(),
                        outcome["sent"].as_boolean() == sa.true(),
                        outcome["business_status"].as_string() == BusinessStatus.SUCCEEDED,
                    ),
                ),
            ),
        )
        .exists()
    )
    rows = await session.scalars(
        select(event.payload_json).where(
            event.tenant_id == run.tenant_id,
            event.conversation_id == run.conversation_id,
            event.run_id != run.id,
            ((event.is_deleted) == sa.false()),
            event.event_type == "TOOL_CALL",
            event.payload_json["state"].as_string() == "STARTED",
            or_(
                event.payload_json["effect"].as_string().is_distinct_from("READ"),
                event.payload_json["source"].as_string() == "MCP",
            ),
            event.payload_json["retry_safety"].as_string().is_distinct_from("READ_ONLY"),
            ~prior_completed_safely,
        )
    )
    for payload in rows:
        call_id = payload.get("tool_call_id") if payload else None
        if isinstance(call_id, str):
            prepared = prepared_fact(call_id, payload)
            state = record_unverified_write(
                state,
                prepared.write_targets,
                prepared.write_operation_key,
                fallback_target=f"tool:{prepared.tool_name or 'unknown'}",
                # The source belongs to another Run; its ID is local to that Run.
            )
    return state


async def execution_checkpoint(
    factory: SessionFactory, run: RunRecord, *, delayed: dict[UUID, dict[str, Any]] | None = None,
) -> tuple[RunnerCheckpoint, DurableRuntimeEventPort, AsyncToolPolicy]:
    async with factory() as session:
        saved_row = (
            await session.execute(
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
                ).where(
                    RunContinuation.run_id == run.id,
                    RunContinuation.tenant_id == run.tenant_id,
                    ((RunContinuation.is_deleted) == sa.false()),
                )
            )
        ).first()
        if run.snapshot_id is None:
            raise RuntimeSnapshotUnavailable("checkpoint requires a frozen snapshot")
        try:
            policy_row = await RuntimeSnapshotStore(session).load_columns(
                run.snapshot_id, run.tenant_id, ("policy_json",)
            )
        except RuntimeSnapshotUnavailable as exc:
            raise RuntimeSnapshotUnavailable("checkpoint snapshot unavailable") from exc
        if policy_row is None:
            raise RuntimeSnapshotUnavailable("checkpoint snapshot unavailable")
        policy_json = policy_row["policy_json"]
        if saved_row is None:
            checkpoint = RunnerCheckpoint()
        else:
            saved_values = tuple(saved_row)
            checkpoint = _checkpoint_values(*saved_values[:7])
            checkpoint = _with_review_state(checkpoint, saved_values[7])
        # 断点 B：用已 RESOLVED 的 COMMAND_REVIEW 中断回填每条待确认命令的 review_outcome，
        # 供 executor 装配 policy.approved_reviews（批准跳过审核、拒绝拦截）使用。
        if checkpoint.pending_reviews:
            checkpoint = replace(
                checkpoint,
                pending_reviews=await _synthesize_review_outcomes(
                    session, run, checkpoint.pending_reviews
                ),
            )
        state = (
            await _replay_state(session, run, policy_json)
            if run.execution_epoch > 1 else FailureState()
        )
        state = await _inherit_unverified_writes(session, run, state)
        checkpoint = replace(checkpoint, failure_state=state.as_payload())
        if run.execution_epoch > 1:
            text, completed = await _latest_completed_tools(
                session, run, delayed, saved_row.context_upto_seq if saved_row else 0,
            )
            checkpoint = _recover_window_limit(checkpoint, completed, text=text)
    policy = AsyncToolPolicy.model_validate(policy_json.get("async_tools", {}))
    return (
        checkpoint,
        DurableRuntimeEventPort(factory, ExecutionIdentity.of(run)),
        policy,
    )
