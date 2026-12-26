"""Durable local long-running Sync Skill ownership fencing and result facts.

Ownership lives in explicit `ToolOperation` columns (never JSON/task identity). Claiming
is a short transaction fenced by the current Run lease/epoch; result commits lock the
Run first and then the operation, requiring a live operation lease and a Run that is
still `WAITING_TOOL` for this call. The completion fact is a canonical `TOOL_CALL` event
that the existing context builder reconstructs as a TOOL message by `tool_call_id`.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from muad_agent_core.adjudication.audit import adjudication_columns, merge_adjudication_diagnostic
from muad_agent_core.sandbox import workspace_layout_from_settings
from muad_agent_core.tools import ToolError
from muad_agent_core.tools.outcome import tool_exception_outcome
from muad_agent_core.tools.result import ToolCompleted, completed_event
from muad_agent_core.tools.result_budget import derive_tool_result_budget
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common import process_settings
from muad_contracts import (
    CompletionMode,
    OperationKind,
    OperationStatus,
    RunStatus,
    ToolCompletedEvent,
    canonical_json,
)
from muad_contracts.canonical import ensure_strict_json
from muad_logging import get_logger
from pydantic import JsonValue, TypeAdapter
from sqlalchemy import DateTime, and_, false, func, literal, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased, load_only
from sqlalchemy.orm.attributes import flag_modified

from ...infrastructure.audit_writer import RuntimeAuditWriter
from ...infrastructure.db import SessionFactory
from ...infrastructure.db_clock import database_now
from ...infrastructure.models.async_tools import ToolOperation
from ...infrastructure.models.runtime import CanonicalEvent, RunRecord
from ...metrics import TOOL_CALLS_METRIC, record_outcome
from ..attachments.output_service import OutputArtifactWriter, OutputScope, register_verified_skill_outputs
from ..attachments.tool_results import preview_head_tail
from ..run_events import EventWriter
from ..runtime_wakeup import arm_runtime_wakeup_on_commit
from ..task_family import skill_family
from ..tool_result_receipts import lock_run_source
from .continuation_service import ExecutionIdentity, ExecutionLeaseLost, ensure_execution, lock_execution_run

logger = get_logger(__name__)

JSON_OBJECT = TypeAdapter(dict[str, JsonValue])
RESULT_EVENT_TYPE = "TOOL_CALL"
RESULT_STREAM_TYPE = "tool.completed"
_TRUST_IDENTITY = ("execution_id", "workspace_relative_dir")


class LocalSkillFenceRejected(RuntimeError):
    """The local execution lost ownership or its Run is no longer waiting for it."""


@dataclass(frozen=True, slots=True)
class LocalSkillOwner:
    """Fencing identity for a claimed LOCAL_SKILL operation."""

    tenant_id: str
    operation_id: UUID
    owner: str
    epoch: int
    run_id: UUID | None = None


def _validate_claim(
    identity: ExecutionIdentity,
    source_tool_call_id: str,
    input_hash: str,
    lease_sec: float,
) -> None:
    if not identity.owner or len(identity.owner) > 128:
        raise ValueError("execution owner must be non-empty and at most 128 characters")
    if not source_tool_call_id or len(source_tool_call_id) > 256:
        raise ValueError("source_tool_call_id must be non-empty and at most 256 characters")
    if not input_hash or len(input_hash) > 128:
        raise ValueError("input_hash must be non-empty and at most 128 characters")
    if isinstance(lease_sec, bool) or not math.isfinite(lease_sec) or lease_sec <= 0:
        raise ValueError("lease_sec must be a finite positive number")


async def _lock_run_for_claim(
    session: AsyncSession,
    identity: ExecutionIdentity,
    actor_user_id: UUID,
    source_tool_call_id: str,
    now: datetime | None,
) -> tuple[RunRecord, datetime, ToolOperation | None]:
    run = await lock_execution_run(session, identity.tenant_id, identity.run_id)
    if run is None:
        raise LocalSkillFenceRejected("Run source missing")
    # 锁后另起语句，才能看到等待期间提交的同一调用。首次登记也要返回 PG 时钟。
    clock = select(func.statement_timestamp().label("instant")).subquery()
    db_now, existing = (await session.execute(
        select(clock.c.instant, ToolOperation).select_from(clock).outerjoin(ToolOperation, and_(
            ToolOperation.tenant_id == run.tenant_id,
            ToolOperation.run_id == run.id,
            ToolOperation.source_tool_call_id == source_tool_call_id,
            ToolOperation.is_deleted == false(),
        ))
    )).one()
    instant = now if now is not None else db_now
    if not isinstance(instant, datetime):
        raise RuntimeError("database clock missing")
    try:
        ensure_execution(run, identity, instant)
    except ExecutionLeaseLost as exc:
        raise LocalSkillFenceRejected(str(exc)) from exc
    if run.cancel_requested or run.user_id != actor_user_id:
        raise LocalSkillFenceRejected("Run cancelled or actor mismatch")
    return run, instant, existing


def _local_submission(raw: Mapping[str, object], source_tool_call_id: str) -> dict[str, JsonValue]:
    """Keep the call ID in its column and execution identity in the recovery trust record."""
    submission = JSON_OBJECT.validate_python(ensure_strict_json(dict(raw)))
    if submission.pop("tool_call_id", source_tool_call_id) != source_tool_call_id:
        raise AppError(ErrorCode.TOOL_RESULT_BINDING_MISMATCH)
    audit = submission.get("audit")
    if isinstance(audit, dict):
        name = submission.get("tool_name")
        if isinstance(name, str) and name and audit.get("tool_name") == name:
            del audit["tool_name"]
        if audit.get("tool_kind") == "SKILL":
            del audit["tool_kind"]
    trust = submission.get("trust")
    if isinstance(trust, dict):
        for key in _TRUST_IDENTITY:
            value = submission.get(key)
            if isinstance(value, str) and value and value == trust.get(key):
                del submission[key]
    return submission


def _new_local_skill_operation(
    run: RunRecord,
    identity: ExecutionIdentity,
    *,
    operation_id: UUID | None,
    actor_user_id: UUID,
    source_tool_call_id: str,
    input_hash: str,
    submission: dict[str, JsonValue],
    instant: datetime,
    lease_sec: float,
) -> ToolOperation:
    frozen_hash = "sha256:" + sha256(canonical_json(submission).encode()).hexdigest()
    return ToolOperation(
        id=operation_id or uuid4(),
        tenant_id=run.tenant_id,
        run_id=run.id,
        owner_type="RUN",
        actor_user_id=actor_user_id,
        source_tool_call_id=source_tool_call_id,
        operation_kind=OperationKind.LOCAL_SKILL,
        completion_mode=CompletionMode.JOIN,
        status=OperationStatus.RUNNING,
        task_snapshot_hash=frozen_hash,
        submission_json=submission,
        input_hash=input_hash,
        submitted_at=instant,
        execution_owner=identity.owner,
        execution_epoch=1,
        execution_lease_until=instant + timedelta(seconds=lease_sec),
    )


def _validate_existing_claim(
    existing: ToolOperation, identity: ExecutionIdentity, input_hash: str, instant: datetime,
) -> None:
    if (
        existing.operation_kind != OperationKind.LOCAL_SKILL
        or existing.input_hash != input_hash
        or existing.completion_mode != CompletionMode.JOIN
        or existing.owner_type != "RUN"
    ):
        raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
    if (
        existing.status != OperationStatus.RUNNING
        or existing.result_event_id is not None
        or existing.cancel_requested
        or existing.execution_owner != identity.owner
        or existing.execution_epoch is None
        or existing.execution_epoch < 1
        or existing.execution_lease_until is None
        or existing.execution_lease_until <= instant
    ):
        raise LocalSkillFenceRejected(
            "existing local Skill operation is not claimable by this execution"
        )


async def claim_local_skill_operation(
    factory: async_sessionmaker[AsyncSession],
    identity: ExecutionIdentity,
    *,
    actor_user_id: UUID,
    source_tool_call_id: str,
    input_hash: str,
    submission_json: Mapping[str, object],
    lease_sec: float,
    operation_id: UUID | None = None,
    now: datetime | None = None,
) -> ToolOperation:
    """Claim a local operation or reuse the live one with the same owner and input hash."""
    _validate_claim(identity, source_tool_call_id, input_hash, lease_sec)
    submission = _local_submission(submission_json, source_tool_call_id)
    async with factory() as session, session.begin():
        run, instant, existing = await _lock_run_for_claim(
            session, identity, actor_user_id, source_tool_call_id, now,
        )
        if existing is not None:
            _validate_existing_claim(existing, identity, input_hash, instant)
            session.expunge(existing)
            return existing
        operation = _new_local_skill_operation(
            run,
            identity,
            operation_id=operation_id,
            actor_user_id=actor_user_id,
            source_tool_call_id=source_tool_call_id,
            input_hash=input_hash,
            submission=submission,
            instant=instant,
            lease_sec=lease_sec,
        )
        session.add(operation)
        await session.flush()
        session.expunge(operation)
        return operation


async def _lock_fenced_operation(
    session: AsyncSession,
    owner: LocalSkillOwner,
    now: datetime | None,
) -> tuple[RunRecord, ToolOperation, datetime]:
    run_id = owner.run_id
    if run_id is None:
        run_id = await session.scalar(
            select(ToolOperation.run_id).where(
                ToolOperation.id == owner.operation_id,
                ToolOperation.tenant_id == owner.tenant_id,
                ToolOperation.operation_kind == OperationKind.LOCAL_SKILL,
                ToolOperation.is_deleted.is_(False),
            )
        )
        if run_id is None:
            raise LocalSkillFenceRejected("local Skill operation missing")
    run = await lock_execution_run(session, owner.tenant_id, run_id)
    if run is None:
        raise LocalSkillFenceRejected("Run source missing")
    # PG 可能在等待行锁前计算同层的时钟。只在外层读取已锁定的操作及此刻的数据库时间。
    locked = select(ToolOperation).where(
        ToolOperation.id == owner.operation_id,
        ToolOperation.tenant_id == owner.tenant_id,
        ToolOperation.run_id == run_id,
        ToolOperation.is_deleted.is_(False),
    ).with_for_update().cte("locked_operation").prefix_with("MATERIALIZED")
    row = (await session.execute(
        select(aliased(ToolOperation, locked), func.clock_timestamp())
        .execution_options(populate_existing=True)
    )).one_or_none()
    if row is None:
        raise LocalSkillFenceRejected("local Skill operation missing")
    operation, db_now = row
    instant = now if now is not None else db_now
    if not isinstance(instant, datetime):
        raise RuntimeError("database clock missing")
    _check_owner_fence(run, operation, owner, instant)
    return run, operation, instant


def _check_owner_fence(
    run: RunRecord,
    operation: ToolOperation,
    owner: LocalSkillOwner,
    now: datetime,
) -> None:
    if (
        operation.operation_kind != OperationKind.LOCAL_SKILL
        or operation.run_id != run.id
        or operation.execution_owner != owner.owner
        or operation.execution_epoch != owner.epoch
        or operation.execution_lease_until is None
        or operation.execution_lease_until <= now
    ):
        raise LocalSkillFenceRejected("operation owner/epoch/lease rejected")
    if (
        run.status != RunStatus.WAITING_TOOL
        or run.cancel_requested
        or (run.deadline_at is not None and run.deadline_at <= now)
    ):
        raise LocalSkillFenceRejected("Run is not waiting for this tool result")
    if operation.cancel_requested:
        raise LocalSkillFenceRejected("operation cancel requested")


def _result_source_id(operation_id: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, f"muad:local-skill:{operation_id}:result")


def _result_artifact_id(completed: ToolCompletedEvent) -> UUID | None:
    for item in completed.artifacts:
        if item.role != "RESULT":
            continue
        try:
            return UUID(item.artifact_id)
        except ValueError:
            return None
    return None


def local_skill_result_payload(
    completed: ToolCompletedEvent,
    *,
    preview: str | None = None,
    artifact_id: UUID | None = None,
) -> dict[str, JsonValue]:
    """Build the inline-shaped canonical `TOOL_CALL` payload for a local Skill result."""
    data = JSON_OBJECT.validate_python(completed.model_dump(mode="json", exclude_none=True))
    data["local_skill"] = True
    reference = artifact_id or _result_artifact_id(completed)
    if reference is not None:
        data["artifact_id"] = str(reference)
    if preview is not None:
        data["preview"] = preview
    elif reference is None and completed.content:
        budget = derive_tool_result_budget()
        data["preview"] = preview_head_tail(
            completed.content,
            head_bytes=budget.preview_head_bytes,
            tail_bytes=budget.preview_tail_bytes,
        )
    return data


def _payload_artifact_id(payload: Mapping[str, JsonValue]) -> UUID | None:
    raw = payload.get("artifact_id")
    if not isinstance(raw, str):
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


async def lock_local_output(
    session: AsyncSession, owner: LocalSkillOwner, call_id: str,
) -> datetime:
    run, operation, _ = await _lock_fenced_operation(session, owner, None)
    if (operation.source_tool_call_id != call_id or operation.result_event_id is not None
            or operation.status != OperationStatus.RUNNING):
        raise LocalSkillFenceRejected("local output no longer writable")
    lease = operation.execution_lease_until
    assert lease is not None  # _check_owner_fence requires a live lease.
    return min(lease, run.deadline_at) if run.deadline_at is not None else lease


async def verify_local_skill_owner(
    factory: SessionFactory,
    owner: LocalSkillOwner,
    *,
    now: datetime | None = None,
) -> None:
    """Re-check ownership and Run wait state before artifact/result writes."""
    async with factory() as session, session.begin():
        await _lock_fenced_operation(session, owner, now)


async def verify_local_skill_commit(factory: SessionFactory, owner: LocalSkillOwner) -> str:
    """Only a locked operation with both completion pointers absent permits compensation."""
    try:
        async with factory() as session, session.begin():
            scope = (
                ToolOperation.id == owner.operation_id,
                ToolOperation.tenant_id == owner.tenant_id,
                ToolOperation.operation_kind == OperationKind.LOCAL_SKILL,
                ToolOperation.is_deleted.is_(False),
            )
            source = (await session.execute(
                select(RunRecord.id, RunRecord.tenant_id, RunRecord.conversation_id)
                .join(ToolOperation, ToolOperation.run_id == RunRecord.id)
                .where(*scope, RunRecord.tenant_id == owner.tenant_id, RunRecord.is_deleted.is_(False))
            )).one_or_none()
            if source is None or (owner.run_id is not None and owner.run_id != source.id):
                return "UNKNOWN"
            run, _ = await lock_run_source(session, owner.tenant_id, source, with_continuation=False)
            operation = (await session.execute(
                select(ToolOperation.result_event_id, ToolOperation.source_tool_call_id)
                .where(*scope, ToolOperation.run_id == run.id).with_for_update()
            )).one_or_none()
            if operation is None:
                return "UNKNOWN"
            pointer = operation.result_event_id
            event = (await session.execute(
                select(CanonicalEvent.payload_json["tool_call_id"].astext).where(
                    CanonicalEvent.id == pointer if pointer is not None
                    else CanonicalEvent.source_event_id == _result_source_id(owner.operation_id),
                    CanonicalEvent.tenant_id == owner.tenant_id,
                    CanonicalEvent.run_id == run.id,
                    CanonicalEvent.event_type == RESULT_EVENT_TYPE,
                    CanonicalEvent.is_deleted == false(),
                )
            )).one_or_none()
            if event is None:
                return "NOT_COMMITTED" if pointer is None else "UNKNOWN"
            return "COMMITTED" if event[0] == operation.source_tool_call_id else "UNKNOWN"
    except Exception:  # noqa: BLE001 - uncertain commit must preserve artifacts
        logger.exception(
            "local_skill_commit_verification_failed", extra={"operation_id": str(owner.operation_id)},
        )
        return "UNKNOWN"


def _update_local_trust(operation: ToolOperation, facts: Mapping[str, object]) -> bool:
    trust = JSON_OBJECT.validate_python(dict(facts))
    previous = operation.submission_json.get("trust")
    if isinstance(previous, dict):
        for key in _TRUST_IDENTITY:
            value = previous.get(key)
            if isinstance(value, str) and value and trust.get(key) != value:
                raise AppError(ErrorCode.TOOL_RESULT_BINDING_MISMATCH)
        if previous == trust:
            # Python equality conflates JSON true and 1. Only skip identical JSON facts.
            if canonical_json(previous) == canonical_json(trust):
                return False
            flag_modified(operation, "submission_json")
    operation.submission_json = {**operation.submission_json, "trust": trust}
    return True


async def persist_local_skill_trust(
    factory: SessionFactory,
    owner: LocalSkillOwner,
    trust_facts: Mapping[str, object],
    *,
    now: datetime | None = None,
) -> None:
    """Persist trust facts under the operation fence before output artifacts are registered."""
    async with factory() as session, session.begin():
        _run, operation, instant = await _lock_fenced_operation(session, owner, now)
        if operation.result_event_id is not None:
            return
        if _update_local_trust(operation, trust_facts):
            operation.update_time = instant


async def _append_local_result(
    session: AsyncSession, run: RunRecord, operation: ToolOperation, payload: dict[str, JsonValue],
) -> UUID:
    event_id = uuid4()
    await EventWriter(session).append(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        event_type=RESULT_EVENT_TYPE,
        stream_type=RESULT_STREAM_TYPE,
        payload=payload,
        artifact_id=_payload_artifact_id(payload),
        source_event_id=_result_source_id(operation.id),
        event_id=event_id,
    )
    return event_id


async def commit_local_skill_result(
    factory: SessionFactory,
    owner: LocalSkillOwner,
    completed: ToolCompletedEvent,
    *,
    preview: str | None = None,
    artifact_id: UUID | None = None,
    trust_facts: Mapping[str, object] | None = None,
    now: datetime | None = None,
) -> UUID:
    """Write the canonical TOOL_CALL completion fact and link result_event_id atomically."""
    payload = local_skill_result_payload(
        completed, preview=preview, artifact_id=artifact_id
    )
    async with factory() as session, session.begin():
        run, operation, instant = await _lock_fenced_operation(session, owner, now)
        name = operation.submission_json.get("tool_name")
        if completed.tool_call_id != operation.source_tool_call_id or (
            isinstance(name, str) and name and name != completed.tool_name
        ):
            raise AppError(ErrorCode.TOOL_RESULT_BINDING_MISMATCH)
        if operation.result_event_id is not None:
            return operation.result_event_id
        if operation.status != OperationStatus.RUNNING:
            raise LocalSkillFenceRejected("operation is not running")
        event_id = await _append_local_result(session, run, operation, payload)
        # Keep final trust and completion in one UPDATE after event allocation has flushed.
        if trust_facts is not None:
            _update_local_trust(operation, trust_facts)
        operation.result_event_id = event_id
        if completed.status == "OK" and not (run.task_family or "").startswith(("skill:", "skill-hash:")):
            skill_key = operation.submission_json.get("skill_key")
            if isinstance(skill_key, str) and skill_key.strip():
                run.task_family = skill_family(skill_key)
        await _finish_local_result(session, run, operation, completed, instant)
    return event_id


def _audit_started_at(raw: object, instant: datetime) -> datetime:
    try:
        started_at = datetime.fromisoformat(str(raw))
        if started_at.tzinfo is None:
            raise ValueError("missing timezone")
        return started_at
    except ValueError:
        logger.warning("local_skill_invalid_audit_timestamp")
        return instant


async def _finish_local_result(
    session: AsyncSession, run: RunRecord, operation: ToolOperation, completed: ToolCompletedEvent,
    instant: datetime,
) -> None:
    operation.status = OperationStatus.COMPLETED
    operation.completed_at = operation.update_time = instant
    # 暂存数据与完成指针一次更新。审计与结果同事务，失败时仍可恢复。
    raw = operation.submission_json.get("audit")
    if isinstance(raw, Mapping):
        operation.submission_json = {k: v for k, v in operation.submission_json.items() if k != "audit"}
    await session.flush()
    await _record_deferred_audit(session, run, raw, completed, instant)
    arm_runtime_wakeup_on_commit(session, "continuation")


async def _record_deferred_audit(
    session: AsyncSession,
    run: RunRecord,
    raw: JsonValue,
    completed: ToolCompletedEvent,
    instant: datetime,
) -> None:
    if not isinstance(raw, Mapping):
        return
    audit = raw.get("adjudication")
    adjudication = audit if isinstance(audit, Mapping) else None
    started_at = _audit_started_at(raw.get("started_at"), instant)
    tool_name = str(raw.get("tool_name") or completed.tool_name)
    tool_kind = str(raw.get("tool_kind") or "SKILL")
    preview = raw.get("args_preview_json")
    outcome = completed.outcome
    status = "OK" if completed.status == "OK" else "ERROR"
    writer = RuntimeAuditWriter(
        tenant_id=run.tenant_id, run_id=run.id, task_id=None,
        conversation_id=run.conversation_id, user_id=run.user_id,
    )
    await writer.record_tool_call(
        tool_call_id=completed.tool_call_id,
        tool_name=tool_name,
        tool_kind=tool_kind,
        prepared_args_hash=str(raw.get("prepared_args_hash") or ""),
        args_preview_json=dict(preview) if isinstance(preview, Mapping) else {},
        status=status,
        start_time=started_at,
        end_time=instant,
        latency_ms=max(0, int((instant - started_at).total_seconds() * 1000)),
        error_code=outcome.error_code,
        error_message=outcome.error_message or None,
        artifact_id=_result_artifact_id(completed),
        business_status=outcome.business_status,
        execution_status=outcome.execution_status,
        failure_layer=outcome.failure_layer,
        exit_code=outcome.exit_code,
        evidence_preview=outcome.evidence_preview or None,
        retryable=outcome.retryable if outcome.error_code else None,
        retry_disposition=outcome.retry_disposition if outcome.error_code else None,
        agent_disposition=outcome.agent_disposition if outcome.error_code else None,
        diagnostic_json=merge_adjudication_diagnostic(outcome.diagnostic, adjudication),
        session=session,
        **adjudication_columns(adjudication),
    )
    record_outcome(TOOL_CALLS_METRIC, status, {"kind": tool_kind, "tool": tool_name})


@dataclass(frozen=True, slots=True)
class LocalSkillProbe:
    cancel: bool
    reason: str | None = None


async def renew_local_skills_batch(
    factory: SessionFactory,
    requests: Sequence[tuple[LocalSkillOwner, float]],
) -> dict[tuple[str, UUID, str, int], bool | None]:
    """None means a matching row was locked. Only a confirmed renewal extends ownership."""
    if not requests:
        return {}
    payload = json.dumps(
        [
            {
                "tenant_id": owner.tenant_id,
                "operation_id": str(owner.operation_id),
                "owner": owner.owner,
                "epoch": owner.epoch,
                "lease_sec": float(lease_sec),
            }
            for owner, lease_sec in requests
        ]
    )
    async with factory() as session, session.begin():
        rows = (
            await session.execute(_RENEW_LOCAL_SKILLS_SQL, {"payload": payload})
        ).all()
    return {
        (row.tenant_id, row.operation_id, row.owner, int(row.epoch)): row.renewed
        for row in rows
    }


_RENEW_LOCAL_SKILLS_SQL = text(
    """
    WITH requested AS (
        SELECT item ->> 'tenant_id' AS tenant_id,
               (item ->> 'operation_id')::uuid AS operation_id,
               item ->> 'owner' AS owner,
               (item ->> 'epoch')::integer AS epoch,
               (item ->> 'lease_sec')::double precision AS lease_sec
        FROM jsonb_array_elements(CAST(:payload AS jsonb)) AS item
    ), locked AS MATERIALIZED (
        SELECT o.id, o.tenant_id, o.status AS operation_status,
               o.execution_owner, o.execution_epoch,
               o.execution_lease_until, o.cancel_requested, r.status AS run_status,
               r.cancel_requested AS run_cancel_requested, r.deadline_at,
               req.owner AS expected_owner, req.epoch AS expected_epoch, req.lease_sec
        FROM requested req
        JOIN runtime.tool_operation o
          ON o.tenant_id = req.tenant_id AND o.id = req.operation_id
        LEFT JOIN runtime.run_record r
          ON r.tenant_id = o.tenant_id AND r.id = o.run_id AND r.is_deleted = false
        WHERE o.is_deleted = false
          AND o.operation_kind = 'LOCAL_SKILL'
          AND o.status IN ('RUNNING', 'COMPLETED')
          AND o.execution_owner = req.owner
          AND o.execution_epoch = req.epoch
        ORDER BY o.tenant_id, o.id
        FOR UPDATE OF o SKIP LOCKED
    ), renewed AS (
        UPDATE runtime.tool_operation o
        SET execution_lease_until = clock_timestamp() + make_interval(secs => l.lease_sec),
            update_time = clock_timestamp()
        FROM locked l
        WHERE o.id = l.id AND o.tenant_id = l.tenant_id
          AND l.operation_status = 'RUNNING'
          AND l.execution_lease_until > clock_timestamp()
          AND (l.deadline_at IS NULL OR l.deadline_at > clock_timestamp())
          AND l.run_status IN ('RUNNING', 'WAITING_TOOL')
          AND l.run_cancel_requested = false AND l.cancel_requested = false
        RETURNING o.id, o.tenant_id
    )
    SELECT req.tenant_id, req.operation_id, req.owner, req.epoch,
           CASE
               WHEN l.id IS NOT NULL THEN rn.id IS NOT NULL OR l.operation_status = 'COMPLETED'
               WHEN EXISTS (
                   SELECT 1 FROM runtime.tool_operation o
                   WHERE o.tenant_id = req.tenant_id AND o.id = req.operation_id
                     AND o.operation_kind = 'LOCAL_SKILL' AND o.is_deleted = false
                     AND o.execution_owner = req.owner AND o.execution_epoch = req.epoch
                     AND o.status IN ('RUNNING', 'COMPLETED')
               ) THEN NULL
               ELSE false
           END AS renewed
    FROM requested req
    LEFT JOIN locked l ON l.tenant_id = req.tenant_id AND l.id = req.operation_id
        AND l.expected_owner = req.owner AND l.expected_epoch = req.epoch
    LEFT JOIN renewed rn ON rn.id = l.id AND rn.tenant_id = l.tenant_id
    """
)


async def probe_local_skills_batch(
    factory: SessionFactory,
    owners: Sequence[LocalSkillOwner],
) -> dict[UUID, LocalSkillProbe]:
    """Batch-read cancellation/ownership facts for active local executions (one query)."""
    if not owners:
        return {}
    params = {
        "tenants": [o.tenant_id for o in owners],
        "operations": [o.operation_id for o in owners],
        "owners": [o.owner for o in owners],
        "epochs": [o.epoch for o in owners],
    }
    async with factory() as session:
        rows = (await session.execute(_PROBE_LOCAL_SKILLS_SQL, params)).all()
    return {
        row.operation_id: LocalSkillProbe(cancel=row.cancel_reason is not None, reason=row.cancel_reason)
        for row in rows
    }


_PROBE_LOCAL_SKILLS_SQL = text(
    """
    SELECT a.operation_id,
           CASE
             WHEN o.id IS NOT NULL
               AND o.status = 'COMPLETED'
               AND o.result_event_id IS NOT NULL
               AND o.is_deleted = false
               THEN NULL
             WHEN o.id IS NULL
               OR o.is_deleted
               OR o.operation_kind <> 'LOCAL_SKILL'
               OR o.status <> 'RUNNING'
               OR o.cancel_requested
               OR o.execution_owner IS DISTINCT FROM a.owner
               OR o.execution_epoch IS DISTINCT FROM a.epoch
               OR o.result_event_id IS NOT NULL
               OR r.id IS NULL
               OR r.is_deleted
               OR r.status NOT IN ('RUNNING', 'WAITING_TOOL')
               OR r.cancel_requested
               THEN 'CANCELLED'
             WHEN o.execution_lease_until IS NULL
               OR o.execution_lease_until <= clock_timestamp()
               THEN 'LEASE_LOST'
             WHEN r.deadline_at IS NOT NULL AND r.deadline_at <= clock_timestamp()
               THEN 'DEADLINE'
             ELSE NULL
           END AS cancel_reason
    FROM unnest(CAST(:tenants AS varchar[]), CAST(:operations AS uuid[]),
                CAST(:owners AS varchar[]), CAST(:epochs AS bigint[]))
        AS a(tenant_id, operation_id, owner, epoch)
    LEFT JOIN runtime.tool_operation o
      ON o.tenant_id = a.tenant_id AND o.id = a.operation_id
    LEFT JOIN runtime.run_record r
      ON r.tenant_id = o.tenant_id AND r.id = o.run_id
    """
)


def interrupted_result(call_id: str, tool_name: str) -> ToolCompletedEvent:
    """Failure fact for an execution interrupted before its result was persisted."""
    message = (
        "Skill execution was interrupted before its result was persisted; "
        "outcome is unknown and the call will not be replayed automatically."
    )
    outcome = tool_exception_outcome(
        code="SKILL_EXECUTION_FAILED",
        message=message,
        retryable=False,
        outcome_known=False,
    )
    content = ToolError(
        "SKILL_EXECUTION_FAILED", message, retryable=False, outcome_known=False
    ).content()
    return completed_event(
        ToolCompleted(
            tool_call_id=call_id,
            tool_name=tool_name,
            status="ERROR",
            outcome=outcome,
            content=content,
            handler_entered=True,
        )
    )


def _interruption(operation: ToolOperation) -> ToolCompletedEvent:
    name = operation.submission_json.get("tool_name")
    return interrupted_result(
        operation.source_tool_call_id, name if isinstance(name, str) and name else "execute",
    )


async def record_local_skill_aborted(factory: SessionFactory, owner: LocalSkillOwner) -> None:
    """Record an interrupted call only if its canonical completion has not been written."""
    async with factory() as session, session.begin():
        row = (await session.execute(
            select(RunRecord, ToolOperation, func.statement_timestamp())
            .join(ToolOperation, ToolOperation.run_id == RunRecord.id)
            .where(
                RunRecord.tenant_id == owner.tenant_id, RunRecord.is_deleted.is_(False),
                ToolOperation.id == owner.operation_id, ToolOperation.tenant_id == owner.tenant_id,
                ToolOperation.operation_kind == OperationKind.LOCAL_SKILL,
                ToolOperation.result_event_id.is_(None), ToolOperation.is_deleted.is_(False),
            )
        )).one_or_none()
        if row is not None:
            run, operation, instant = row
            await _record_deferred_audit(
                session, run, operation.submission_json.get("audit"), _interruption(operation), instant,
            )


def _can_recover(run: RunRecord, operation: ToolOperation, instant: datetime) -> bool:
    return (
        run.status == RunStatus.WAITING_TOOL
        and not run.cancel_requested
        and not operation.cancel_requested
        and (run.deadline_at is None or run.deadline_at > instant)
    )


def _output_scope(run: RunRecord) -> OutputScope:
    return OutputScope(
        run.tenant_id, run.id, run.conversation_id, agent_id=run.agent_id, user_id=run.user_id,
    )


async def _revalidate_recovered_trust(
    factory: SessionFactory, candidate: ToolOperation, now: datetime | None,
    scope: OutputScope, trust: Mapping[str, object],
) -> None:
    settings = process_settings()
    workspace = workspace_layout_from_settings(settings).workspace_dir(
        tenant_id=scope.tenant_id, user_id=str(scope.user_id), agent_id=str(scope.agent_id)
    )
    writer = OutputArtifactWriter(
        artifact_root=settings.artifact_root, session_factory=lambda: factory, scope=scope,
    )

    async def guard(session: AsyncSession) -> datetime | None:
        locked, operation, instant = await _lock_recovery(session, candidate, now)
        if (locked is None or operation is None or not _can_recover(locked, operation, instant)
                or _output_scope(locked) != scope):
            raise LocalSkillFenceRejected("recovery ownership lost")
        return locked.deadline_at

    try:
        entries = await register_verified_skill_outputs(
            writer, trust_facts=trust, workspace_root=workspace, guard=guard,
        )
    except Exception as exc:  # noqa: BLE001 - recovery must keep the committed result fact
        logger.warning(
            "local_skill_recovery_trust_check_failed",
            extra={"operation_id": str(candidate.id), "error_type": type(exc).__name__},
        )
        return
    invalid = [entry for entry in entries if entry.get("error")]
    if invalid:
        logger.warning(
            "local_skill_recovery_trust_invalid",
            extra={"operation_id": str(candidate.id), "invalid_count": len(invalid)},
        )


@dataclass(slots=True)
class RecoveryCursor:
    after: tuple[datetime, UUID] | None = None


async def recover_expired_local_skills(
    factory: SessionFactory,
    *,
    now: datetime | None = None,
    limit: int = 64,
    cursor: RecoveryCursor | None = None,
) -> int:
    op = ToolOperation
    moment = func.now() if now is None else literal(now, type_=DateTime(timezone=True))
    query = select(op).options(load_only(
        op.id, op.run_id, op.tenant_id, op.execution_owner, op.execution_epoch,
        op.execution_lease_until, op.result_event_id,
    )).where(
        op.operation_kind == OperationKind.LOCAL_SKILL, op.status == OperationStatus.RUNNING,
        op.execution_lease_until.is_not(None), op.execution_lease_until < moment,
        op.is_deleted == false(),
    ).order_by(op.execution_lease_until, op.id).limit(limit)
    if cursor and cursor.after:
        query = query.where(tuple_(op.execution_lease_until, op.id) > cursor.after)
    async with factory() as session:
        candidates = list(await session.scalars(query))
    if cursor is not None:
        last = candidates[-1] if candidates and len(candidates) == limit else None
        cursor.after = (last.execution_lease_until, last.id) if last and last.execution_lease_until else None
    recovered = 0
    for candidate in candidates:
        try:
            recovered += await _recover_expired_one(factory, candidate, now)
        except Exception:
            logger.exception("local_skill_recovery_failed", extra={"operation_id": str(candidate.id)})
    return recovered


async def _lock_recovery(
    session: AsyncSession, candidate: ToolOperation, now: datetime | None,
) -> tuple[RunRecord | None, ToolOperation | None, datetime]:
    run = await lock_execution_run(session, candidate.tenant_id, candidate.run_id)
    operation = await session.scalar(select(ToolOperation).where(
        ToolOperation.id == candidate.id, ToolOperation.tenant_id == candidate.tenant_id,
        ToolOperation.run_id == candidate.run_id,
        ToolOperation.operation_kind == OperationKind.LOCAL_SKILL,
        ToolOperation.execution_epoch == candidate.execution_epoch,
        ToolOperation.execution_owner == candidate.execution_owner,
        ToolOperation.status == OperationStatus.RUNNING, ToolOperation.is_deleted.is_(False),
    ).with_for_update())
    instant = now if now is not None else await database_now(session)
    if (
        operation is None
        or operation.execution_lease_until is None
        or operation.execution_lease_until > instant
    ):
        return run, None, instant
    return run, operation, instant


async def _recover_expired_one(
    factory: SessionFactory, candidate: ToolOperation, now: datetime | None,
) -> int:
    async with factory() as session, session.begin():
        run, operation, instant = await _lock_recovery(session, candidate, now)
        if operation is None:
            return 0
        if run is None:
            operation.status = OperationStatus.FAILED
            operation.error_code = "LOCAL_SKILL_RUN_MISSING"
            operation.completed_at = operation.update_time = instant
            return 1
        if not _can_recover(run, operation, instant):
            operation.status = (
                OperationStatus.CANCELLED
                if operation.cancel_requested or run.cancel_requested
                else OperationStatus.FAILED
            )
            operation.completed_at = operation.update_time = instant
            await session.flush()
            if operation.result_event_id is None:
                await _record_deferred_audit(
                    session, run, operation.submission_json.get("audit"), _interruption(operation), instant,
                )
            return 1
        trust = operation.submission_json.get("trust")
        if not isinstance(trust, Mapping) or not trust.get("outputs"):
            return await _recover_waiting_result(session, run, operation, instant)
        if operation.result_event_id and not await _has_result(session, run, operation):
            return await _recover_interrupted(session, run, operation, instant)
        scope = _output_scope(run)
    await _revalidate_recovered_trust(factory, candidate, now, scope, trust)
    async with factory() as session, session.begin():
        run, operation, instant = await _lock_recovery(session, candidate, now)
        if run is None or operation is None or not _can_recover(run, operation, instant):
            return 0
        return await _recover_waiting_result(session, run, operation, instant)


async def _has_result(session: AsyncSession, run: RunRecord, operation: ToolOperation) -> bool:
    return await session.scalar(select(CanonicalEvent.id).where(
        CanonicalEvent.id == operation.result_event_id,
        CanonicalEvent.tenant_id == run.tenant_id, CanonicalEvent.run_id == run.id,
        CanonicalEvent.event_type == RESULT_EVENT_TYPE, CanonicalEvent.is_deleted.is_(False),
        CanonicalEvent.payload_json["tool_call_id"].astext == operation.source_tool_call_id,
    )) is not None


async def _recover_waiting_result(
    session: AsyncSession,
    run: RunRecord,
    operation: ToolOperation,
    instant: datetime,
) -> int:
    if operation.result_event_id and await _has_result(session, run, operation):
        operation.status = OperationStatus.COMPLETED
        operation.completed_at = operation.update_time = instant
        await session.flush()
        arm_runtime_wakeup_on_commit(session, "continuation")
        return 1
    return await _recover_interrupted(session, run, operation, instant)


async def _recover_interrupted(
    session: AsyncSession, run: RunRecord, operation: ToolOperation, instant: datetime,
) -> int:
    completed = _interruption(operation)
    operation.result_event_id = await _append_local_result(
        session, run, operation, local_skill_result_payload(completed),
    )
    await _finish_local_result(session, run, operation, completed, instant)
    return 1
