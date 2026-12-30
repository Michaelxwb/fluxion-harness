"""Rebuild missing terminal result intents only from a verifiable original event."""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from muad_agent_core.tools.result_budget import preview_head_tail
from muad_contracts import CompletionMode, TaskStatus, TerminalStatus, WaitKind, canonical_json
from muad_logging import get_logger
from pydantic import JsonValue
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only

from ..infrastructure.models.runtime_operations import RuntimeResultOutbox as Outbox
from ..infrastructure.models.task import TaskEvent as Event
from ..infrastructure.models.task import TaskExecution as Task
from .task_events import EntityType, TaskEventType
from .terminal_tasks import TerminalChange, has_result_owner, lock_task_tree, result_values

logger = get_logger(__name__)


def _join_child(child: type[Task]) -> sa.ColumnElement[bool]:
    return sa.and_(
        child.parent_id.is_not(None), child.source_run_id.is_(None),
        child.completion_mode == CompletionMode.JOIN,
    )


def _terminal_event(task: type[Task]) -> sa.ColumnElement[bool]:
    return sa.and_(
        Event.tenant_id == task.tenant_id, Event.entity_type == EntityType.EXECUTION.value,
        Event.entity_id == task.id, Event.is_deleted.is_(False),
        Event.occurred_at == task.finished_at,
        sa.or_(Event.event_type == task.status, sa.and_(
            task.status == TerminalStatus.FAILED.value,
            Event.event_type == TaskEventType.DEADLINE_EXCEEDED.value,
        )),
    )


def _issued(task: type[Task]) -> sa.ColumnElement[bool]:
    return sa.and_(
        Outbox.task_event_id == Event.id, Outbox.task_id == task.id,
        Outbox.tenant_id == task.tenant_id, Outbox.is_deleted == sa.false(),
        Outbox.operation_id == task.source_operation_id, Outbox.task_snapshot_hash == task.snapshot_hash,
    )


def missing_result() -> sa.ColumnElement[bool]:
    """Exclude incomplete evidence from retention, including missing terminal events."""
    root = sa.and_(Task.parent_id.is_(None), Task.source_run_id.is_not(None))
    issued = (
        sa.select(Event.id).join(Outbox, _issued(Task))
        .where(_terminal_event(Task)).correlate(Task).exists()
    )
    return sa.and_(Task.source_operation_id.is_not(None), sa.or_(root, _join_child(Task)), ~issued)


def _parent_identity(child: type[Task], parent: type[Task]) -> sa.ColumnElement[bool]:
    return sa.and_(
        parent.id == child.parent_id, parent.tenant_id == child.tenant_id,
        child.root_id == sa.func.coalesce(parent.root_id, parent.id),
        parent.actor_user_id == child.actor_user_id, parent.agent_id == child.agent_id,
        parent.is_deleted.is_(False),
    )


def _waiting_for(child: type[Task], parent: type[Task]) -> sa.ColumnElement[bool]:
    operation = sa.func.jsonb_build_object(
        "operation_id", child.source_operation_id, "call_id", child.source_tool_call_id,
        "consumed_event_id", sa.null(),
    )
    return sa.and_(
        _parent_identity(child, parent), parent.cancel_requested.is_(False),
        parent.status == TaskStatus.WAITING_EXTERNAL.value,
        parent.wait_kind == WaitKind.ASYNC_OPERATION.value,
        parent.wait_payload_json["operations"].contains(sa.func.jsonb_build_array(operation)),
    )


def waiting_candidates(
    limit: int, after: tuple[datetime, UUID] | None, until: datetime | None,
) -> sa.Select[tuple[Task, list[UUID | None] | None, datetime, bool]]:
    """Use the same PG clock for the scan bound and the returned page time."""
    now = sa.func.statement_timestamp(type_=sa.DateTime(timezone=True))
    candidates = (
        sa.select(
            Task.id, Task.tenant_id, Task.actor_user_id, Task.agent_id, Task.root_id, Task.status,
            Task.is_deleted, Task.wait_kind, Task.cancel_requested, Task.wait_payload_json, Task.update_time,
        )
        .where(
            Task.status == TaskStatus.WAITING_EXTERNAL.value, Task.cancel_requested.is_(False),
            Task.update_time <= (until if until is not None else now),
            sa.tuple_(Task.update_time, Task.id) > after if after else sa.true(),
            Task.wait_kind == WaitKind.ASYNC_OPERATION.value, Task.is_deleted.is_(False),
        )
        .order_by(Task.update_time, Task.id).limit(limit + 1).subquery()
    )
    page = (
        sa.select(candidates, (sa.func.count().over() > limit).label("has_more"))
        .order_by(candidates.c.update_time, candidates.c.id).limit(limit).cte("waiting")
    )
    parent = aliased(Task, page)
    child = aliased(Task)
    gaps = (
        sa.select(child.parent_id, child.tenant_id, sa.func.array_agg(Event.id).label("missing"))
        .select_from(parent).join(child, _waiting_for(child, parent))
        .outerjoin(Event, _terminal_event(child)).outerjoin(Outbox, _issued(child))
        .where(
            _join_child(child), child.source_operation_id.is_not(None), child.is_deleted.is_(False),
            child.status.in_(tuple(TerminalStatus)), Outbox.id.is_(None),
        ).group_by(child.parent_id, child.tenant_id).subquery()
    )
    return (
        sa.select(parent, gaps.c.missing, now, page.c.has_more)
        .options(load_only(
            parent.id, parent.tenant_id, parent.actor_user_id, parent.wait_payload_json, parent.update_time,
        ))
        .outerjoin(gaps, sa.and_(gaps.c.parent_id == parent.id, gaps.c.tenant_id == parent.tenant_id))
        .order_by(parent.update_time, parent.id)
    )


def _projection(task: Task, event: Event) -> dict[str, JsonValue] | None:
    reference = event.payload_json.get("result_reference")
    if reference is None:
        return None
    if not isinstance(reference, dict) or task.result_json is None:
        raise ValueError("invalid result reference")
    text = canonical_json(task.result_json)
    data = text.encode()
    if reference.get("size") != len(data):
        raise ValueError("result reference does not match the terminal result")
    preview = preview_head_tail(text, head_bytes=2048, tail_bytes=2048)
    if "artifact_id" not in reference:
        return {"truncated": True, "original_bytes": len(data), "preview": preview}
    if reference.get("checksum") != "sha256:" + sha256(data).hexdigest():
        raise ValueError("artifact checksum does not match the terminal result")
    return {"artifact": {
        "artifact_id": str(UUID(str(reference["artifact_id"]))), "size": len(data),
        "checksum": reference["checksum"], "preview": preview,
    }}


async def _locked_source(
    session: AsyncSession, tenant_id: str, event_id: UUID, waiting_parent: UUID | None,
) -> tuple[Task, Event] | None:
    other = aliased(Event)
    ambiguous = sa.select(other.id).where(
        other.tenant_id == Task.tenant_id, other.entity_type == EntityType.EXECUTION.value,
        other.entity_id == Task.id, other.id != Event.id,
        other.event_type.in_((*TerminalStatus, TaskEventType.DEADLINE_EXCEEDED)),
    ).correlate(Task, Event).exists()
    query = sa.select(Task).join(Event, _terminal_event(Task)).where(
        Task.tenant_id == tenant_id, Event.id == event_id,
        Task.status.in_(tuple(TerminalStatus)), Task.is_deleted.is_(False),
    )
    task = await session.scalar(query.options(load_only(
        Task.id, Task.tenant_id, Task.parent_id, Task.root_id,
    )))
    if task is None or (waiting_parent is not None and task.parent_id != waiting_parent):
        return None
    await lock_task_tree(session, task)
    if task.parent_id is not None:
        parent = aliased(Task)
        bound = _waiting_for if waiting_parent is not None else _parent_identity
        query = query.join(parent, bound(Task, parent)).where(parent.id == task.parent_id)
    source = (await session.execute(
        query.add_columns(Event).where(Task.id == task.id, ~ambiguous)
        .options(load_only(
            Task.id, Task.tenant_id, Task.actor_user_id, Task.parent_id, Task.source_run_id,
            Task.source_tool_call_id, Task.source_operation_id, Task.completion_mode,
            Task.snapshot_hash, Task.status, Task.result_json, Task.error_code, Task.error_message,
        ))
        .execution_options(populate_existing=True)
        .with_for_update(of=(Task, Event))
    )).one_or_none()
    if source is None or not has_result_owner(source[0]) or not source[0].source_tool_call_id:
        return None
    return source[0], source[1]


async def repair_result(
    session: AsyncSession, *, tenant_id: str, event_id: UUID, waiting_parent: UUID | None = None,
) -> Literal["UNVERIFIED", "EXISTS", "REPAIRED"]:
    """A stale request may observe a previously inserted result, never reset it."""
    source = await _locked_source(session, tenant_id, event_id, waiting_parent)
    if source is None:
        return "UNVERIFIED"
    task, event = source
    issued = (await session.execute(sa.select(
        Outbox.is_deleted, Outbox.task_id, Outbox.operation_id, Outbox.task_snapshot_hash,
    ).where(
        Outbox.tenant_id == tenant_id, Outbox.task_event_id == event.id,
    ))).all()
    if issued:
        expected = (False, task.id, task.source_operation_id, task.snapshot_hash)
        return "EXISTS" if len(issued) == 1 and tuple(issued[0]) == expected else "UNVERIFIED"
    if task.status == TerminalStatus.COMPLETED.value and task.result_json is None:
        return "UNVERIFIED"
    try:
        change = TerminalChange(
            status=TerminalStatus(task.status), result=task.result_json,
            outbox_result=_projection(task, event), error_code=task.error_code,
            error_message=task.error_message,
        )
        values = result_values(task, change, event)
    except (TypeError, ValueError) as exc:
        logger.warning("task_result_repair_unverified", extra={
            "task_event_id": str(event_id), "error_type": type(exc).__name__,
        })
        return "UNVERIFIED"
    inserted = await session.scalar(
        insert(Outbox).values(**values)
        .on_conflict_do_nothing(
            index_elements=[Outbox.task_event_id], index_where=Outbox.is_deleted == sa.false(),
        )
        .returning(Outbox.id)
    )
    return "REPAIRED" if inserted else "UNVERIFIED"
