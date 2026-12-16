"""A failed optional enqueue rolls back its savepoint, never a completed Run."""

import json
import uuid
from types import SimpleNamespace
from typing import Any, cast

import sqlalchemy as sa
from muad_common import process_settings
from muad_contracts import ResolvedAgent
from muad_contracts.memory import MemoryResumeRef
from muad_logging import get_logger
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.runtime import (
    CanonicalEvent,
    MemoryConsolidationJob,
    RunRecord,
)
from ..infrastructure.runtime_snapshot_store import (
    RuntimeSnapshotStore,
    RuntimeSnapshotUnavailable,
)
from .memory_observability import after_commit, observe
from .memory_resume_queries import _decision
from .memory_tools import memory_write_enabled
from .run_service import execution_defaults_of
from .runtime_wakeup import arm_runtime_wakeup_on_commit

logger = get_logger(__name__)


async def enqueue_completed(session: AsyncSession, run: RunRecord, *, through_seq: int) -> bool:
    identity = {"tenant_id": run.tenant_id, "run_id": str(run.id)}
    if run.status != "COMPLETED":
        return False
    try:
        async with session.begin_nested():
            added = await _insert(session, run, through_seq)
            if added:
                after_commit(session, "memory_consolidation_enqueue_total", labels={"outcome": "OK"})
    except (SQLAlchemyError, ValueError, ValidationError) as exc:
        observe("memory_consolidation_enqueue_total", labels={"outcome": "ERROR"})
        logger.warning("memory_job_enqueue_failed", extra=identity | {"error_type": type(exc).__name__})
        return False
    if added:
        arm_runtime_wakeup_on_commit(session, "memory")
    return added


async def _insert(session: AsyncSession, run: RunRecord, through_seq: int) -> bool:
    # 队列上限是**进程级**容量护栏：到界后不再为新的完成 Run 入队（不阻塞终态提交），
    # 已有 job 继续由 MemorySupervisor 有界消费；积压不会无限增长。
    pending = await session.scalar(
        select(func.count())
        .select_from(MemoryConsolidationJob)
        .where(
            MemoryConsolidationJob.tenant_id == run.tenant_id,
            MemoryConsolidationJob.is_deleted.is_(False),
            MemoryConsolidationJob.status.in_(("PENDING", "RUNNING", "RETRY")),
        )
    )
    if int(pending or 0) >= process_settings().memory_consolidation_queue_max:
        observe("memory_consolidation_enqueue_total", labels={"outcome": "QUEUE_FULL"})
        return False
    if run.snapshot_id is None:
        raise ValueError("source snapshot unavailable")
    try:
        snapshot = await RuntimeSnapshotStore(session).load_columns(
            run.snapshot_id,
            run.tenant_id,
            ("id", "policy_json", "agent_json"),
            for_key_share=True,
        )
    except RuntimeSnapshotUnavailable as exc:
        raise ValueError("source snapshot unavailable") from exc
    if snapshot is None:
        raise ValueError("source snapshot unavailable")
    policy = execution_defaults_of(snapshot["policy_json"]).memory_policy
    agent = ResolvedAgent.model_validate(snapshot["agent_json"])
    if not policy.consolidation_enabled or not memory_write_enabled(
        agent.runtime_config, default=policy.write_enabled
    ):
        return False
    user_messages, revision, reference = await _enqueue_inputs(
        session, run, through_seq=through_seq
    )
    if user_messages < policy.consolidation_min_user_messages:
        return False
    result = await session.execute(
        insert(MemoryConsolidationJob)
        .values(
            tenant_id=run.tenant_id,
            run_id=run.id,
            snapshot_id=snapshot["id"],
            conversation_id=run.conversation_id,
            user_id=run.user_id,
            through_seq=through_seq,
            enqueued_scope_revision=revision or 0,
            resume_ref_json=reference.model_dump(mode="json") if reference else None,
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "run_id"])
        .returning(MemoryConsolidationJob.id)
    )
    return result.scalar_one_or_none() is not None


_INPUTS_SQL = sa.text(
    """
    SELECT
        (SELECT count(*)
         FROM runtime.canonical_event
         WHERE tenant_id = :tenant_id
           AND conversation_id = :conversation_id
           AND seq <= :through_seq
           AND event_type = 'USER_MESSAGE'
           AND is_deleted = false) AS user_messages,
        COALESCE((SELECT revision
                  FROM runtime.memory_scope
                  WHERE tenant_id = :tenant_id AND user_id = :user_id), 0) AS scope_revision,
        COALESCE((SELECT jsonb_agg(jsonb_build_object(
                        'id', e.id,
                        'event_type', e.event_type,
                        'payload_json', e.payload_json,
                        'source_event_id', e.source_event_id,
                        'submission_id', e.submission_id
                    ) ORDER BY e.seq DESC)
                  FROM runtime.canonical_event e
                  WHERE e.tenant_id = :tenant_id
                    AND e.run_id = :run_id
                    AND e.event_type IN ('MEMORY_RESUME_RESOLVED', 'MEMORY_RESUME_OPTIONS')
                    AND e.seq <= :through_seq
                    AND e.is_deleted = false), '[]'::jsonb)::text AS resume_events
    """
)


async def _enqueue_inputs(
    session: AsyncSession, run: RunRecord, *, through_seq: int
) -> tuple[int, int, MemoryResumeRef | None]:
    """一次查询取齐用户消息计数、scope revision 与 resume 事件（只读所需列）。"""
    row = (
        await session.execute(
            _INPUTS_SQL,
            {
                "tenant_id": run.tenant_id,
                "conversation_id": run.conversation_id,
                "user_id": run.user_id,
                "run_id": run.id,
                "through_seq": through_seq,
            },
        )
    ).mappings().one()
    events = _resume_events_from_json(str(row["resume_events"] or "[]"))
    reference = _decision(cast(Any, events), None).reference
    return int(row["user_messages"] or 0), int(row["scope_revision"] or 0), reference


def _resume_events_from_json(raw: str) -> list[Any]:
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise ValueError("resume events must be a JSON array")
    events: list[Any] = []
    for item in parsed:
        if not isinstance(item, dict):
            raise ValueError("resume event must be a JSON object")
        source = item.get("source_event_id")
        submission = item.get("submission_id")
        events.append(
            SimpleNamespace(
                id=uuid.UUID(str(item["id"])),
                event_type=str(item["event_type"]),
                payload_json=item.get("payload_json") or {},
                source_event_id=None if source is None else uuid.UUID(str(source)),
                submission_id=None if submission is None else uuid.UUID(str(submission)),
            )
        )
    return events


async def _reference(session: AsyncSession, run: RunRecord, through_seq: int) -> MemoryResumeRef | None:
    rows = await session.execute(
        sa.select(
            CanonicalEvent.id,
            CanonicalEvent.event_type,
            CanonicalEvent.payload_json,
            CanonicalEvent.source_event_id,
            CanonicalEvent.submission_id,
        )
        .where(
            CanonicalEvent.tenant_id == run.tenant_id,
            CanonicalEvent.run_id == run.id,
            CanonicalEvent.event_type.in_(
                ("MEMORY_RESUME_RESOLVED", "MEMORY_RESUME_OPTIONS")
            ),
            CanonicalEvent.seq <= through_seq,
            CanonicalEvent.is_deleted.is_(False),
        )
        .order_by(CanonicalEvent.seq.desc())
    )
    events = [
        SimpleNamespace(
            id=row.id,
            event_type=row.event_type,
            payload_json=row.payload_json,
            source_event_id=row.source_event_id,
            submission_id=row.submission_id,
        )
        for row in rows
    ]
    # 完成 Run 的入队看整条 Run 的最终决定；submission 过滤只属于单次请求的 resume_decision。
    return _decision(cast(Any, events), None).reference
