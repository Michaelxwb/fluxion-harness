"""Run 取消终态：同一行锁事务内收尾 CANCELLED、释放准入并写事件。"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import RunStatus
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.runtime import RunInterrupt, RunRecord
from .channel_notifications import (
    KIND_RUN_COMPLETED,
    run_terminal_delivery_key,
    write_run_notification,
)
from .human_input_resolution import CANCELLED, append_human_input_resolved
from .memory_confirmation_outcome import confirmation_result_text
from .run_admission import release_admission_in
from .run_events import EventWriter

CANCEL_EVENT = "CANCEL"
RUN_COMPLETED_EVENT = "run.completed"
INTERRUPT_WAITING = "WAITING"
INTERRUPT_CANCELLED = "CANCELLED"


async def finalize_cancelled_run(
    session: AsyncSession,
    run: RunRecord,
    now: datetime,
    *,
    reason: str = "cancelled",
    expected_status: RunStatus | None = None,
) -> bool:
    """把已行锁的 Run 收尾为 CANCELLED；CAS 落败抛 RUN_BUSY，由调用方决定重试。"""
    changed = await session.scalar(
        sa.update(RunRecord)
        .where(
            RunRecord.id == run.id,
            RunRecord.tenant_id == run.tenant_id,
            RunRecord.is_deleted.is_(False),
            RunRecord.status == (expected_status or run.status),
        )
        .values(
            status=RunStatus.CANCELLED,
            cancel_requested=True,
            end_time=now,
            lease_owner=None,
            lease_until=None,
            queue_stage=None,
            update_time=now,
        )
        .returning(RunRecord.id)
    )
    if changed is None:
        raise AppError(ErrorCode.RUN_BUSY)
    await release_admission_in(session, run=run)
    await _close_waiting_interrupts(session, run, now, reason=reason)
    await _append_cancelled_events(session, run, reason=reason)
    return True


async def _close_waiting_interrupts(
    session: AsyncSession, run: RunRecord, now: datetime, *, reason: str
) -> None:
    """把仍在 WAITING 的中断标为取消，并写下可重放的关闭事实。"""
    rows = list(
        await session.scalars(
            sa.select(RunInterrupt)
            .where(
                RunInterrupt.run_id == run.id,
                RunInterrupt.tenant_id == run.tenant_id,
                RunInterrupt.status == INTERRUPT_WAITING,
                RunInterrupt.is_deleted.is_(False),
            )
            .with_for_update()
        )
    )
    writer = EventWriter(session)
    for row in rows:
        row.status = INTERRUPT_CANCELLED
        row.resolution_json = {"reason": reason}
        row.resolved_at = now
        row.update_time = now
        if row.interrupt_type == "HUMAN_INPUT":
            await append_human_input_resolved(
                session,
                run,
                row,
                outcome=CANCELLED,
            )
        elif row.interrupt_type == "MEMORY_CONFIRMATION":
            text = confirmation_result_text(CANCELLED) or ""
            await writer.append(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                event_type="MEMORY_CONFIRMATION_RESOLVED",
                payload={
                    "proposal_id": str(row.id),
                    "outcome": CANCELLED,
                    "saved": False,
                    "text": text,
                    "delta": text,
                    "reason": "cancelled",
                },
                source_event_id=row.id,
            )


async def _append_cancelled_events(
    session: AsyncSession, run: RunRecord, *, reason: str
) -> None:
    """取消的持久事件：CANCEL 业务事实 + 终态 `RUN_COMPLETED(CANCELLED)`（SSE 排空）。"""
    writer = EventWriter(session)
    await writer.append(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        event_type=CANCEL_EVENT,
        payload={"reason": reason},
    )
    terminal_event_id = uuid.uuid4()
    await writer.append(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        event_type="RUN_COMPLETED",
        stream_type=RUN_COMPLETED_EVENT,
        payload={"status": str(RunStatus.CANCELLED), "final_text": "", "reason": reason},
        event_id=terminal_event_id,
    )
    await write_run_notification(
        session,
        run=run,
        kind=KIND_RUN_COMPLETED,
        delivery_key=run_terminal_delivery_key(run.id),
        event_id=terminal_event_id,
        push_messages=True,
    )
