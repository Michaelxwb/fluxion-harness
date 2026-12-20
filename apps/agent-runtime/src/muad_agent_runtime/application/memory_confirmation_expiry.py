"""Parent-first expiration of a proposal; no synthetic user confirmation."""

import asyncio
from uuid import UUID

import sqlalchemy as sa
from muad_logging import get_logger
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactory
from ..infrastructure.db_clock import database_now
from ..infrastructure.models.async_tools import RunContinuation
from ..infrastructure.models.runtime import Conversation, RunInterrupt, RunRecord
from .event_tail_hub import get_event_tail_hub
from .memory_commands import MemoryWriteContext
from .memory_observability import after_commit, observe
from .memory_service import MemoryService
from .run_events import EventWriter

logger = get_logger(__name__)


async def expire_confirmations(factory: SessionFactory, *, batch_size: int = 100) -> int:
    if isinstance(batch_size, bool) or not 1 <= batch_size <= 1000:
        raise ValueError("invalid confirmation expiry batch")
    async with factory() as session:
        references = (
            await session.execute(
                select(
                    RunInterrupt.id, RunInterrupt.tenant_id, RunInterrupt.run_id, RunInterrupt.conversation_id
                )
                .where(
                    RunInterrupt.interrupt_type == "MEMORY_CONFIRMATION",
                    RunInterrupt.status == "WAITING",
                    ((RunInterrupt.is_deleted) == sa.false()),
                    RunInterrupt.expires_at <= func.statement_timestamp(),
                )
                .order_by(RunInterrupt.expires_at, RunInterrupt.id)
                .limit(batch_size)
            )
        ).all()
    count = 0
    changed_conversations: dict[tuple[str, UUID], None] = {}
    for interrupt_id, tenant, run_id, conversation_id in references:
        try:
            async with factory.begin() as session:
                changed = await _expire(session, interrupt_id, tenant, run_id, conversation_id)
            if changed:
                changed_conversations[(tenant, conversation_id)] = None
            count += int(changed)
        except SQLAlchemyError as exc:
            logger.warning(
                "memory_confirmation_expiry_failed",
                extra={"proposal_id": str(interrupt_id), "error_type": type(exc).__name__},
            )
            observe("memory_confirmation_total", labels={"outcome": "ERROR"})
    # 提交后按会话合并唤醒，避免逐条等待跨进程通知；提示失败只降级为周期补查。
    if changed_conversations:
        await asyncio.gather(
            *(
                get_event_tail_hub().publish(
                    tenant_id=tenant,
                    conversation_id=conversation_id,
                    state_change=True,
                )
                for tenant, conversation_id in changed_conversations
            )
        )
    return count


async def _expire(
    session: AsyncSession, interrupt_id: UUID, tenant: str, run_id: UUID, conversation_id: UUID
) -> bool:
    owned = await _locked_confirmation(session, interrupt_id, tenant, run_id, conversation_id)
    if owned is None:
        return False
    interrupt, user_id = owned
    await MemoryService.lock_scope(
        session,
        MemoryWriteContext(
            tenant_id=tenant, user_id=user_id, actor_type="SYSTEM", actor_id="memory-confirmation-expiry"
        ),
    )
    now = await database_now(session)
    if interrupt.expires_at is None or interrupt.expires_at > now:
        return False
    text = "记忆提议已过期，未保存；可以继续对话或重新提出记忆请求。"
    payload = {
        "proposal_id": str(interrupt_id),
        "outcome": "EXPIRED",
        "saved": False,
        "text": text,
        "delta": text,
    }
    await EventWriter(session).append(
        tenant_id=tenant,
        conversation_id=conversation_id,
        run_id=run_id,
        event_type="MEMORY_CONFIRMATION_RESOLVED",
        source_event_id=interrupt_id,
        stream_type="message.delta",
        payload=payload,
    )
    interrupt.status, interrupt.resolved_at, interrupt.update_time = "EXPIRED", now, now
    interrupt.resolution_json = payload
    after_commit(session, "memory_confirmation_total", labels={"outcome": "EXPIRED"})
    return True


async def _locked_confirmation(
    session: AsyncSession, interrupt_id: UUID, tenant: str, run_id: UUID, conversation_id: UUID
) -> tuple[RunInterrupt, UUID] | None:
    conversation = (
        await session.execute(
            select(Conversation.id, Conversation.user_id)
            .where(
                Conversation.id == conversation_id,
                Conversation.tenant_id == tenant,
                ((Conversation.is_deleted) == sa.false()),
            )
            .with_for_update()
        )
    ).first()
    run = (
        await session.execute(
            select(RunRecord.id, RunRecord.user_id)
            .where(
                RunRecord.id == run_id,
                RunRecord.tenant_id == tenant,
                RunRecord.conversation_id == conversation_id,
                ((RunRecord.is_deleted) == sa.false()),
            )
            .with_for_update()
        )
    ).first()
    if run is None or conversation is None or run.user_id != conversation.user_id:
        return None
    await session.scalar(
        select(RunContinuation.id)
        .where(RunContinuation.tenant_id == tenant, RunContinuation.run_id == run_id)
        .with_for_update()
    )
    interrupt = await session.scalar(
        select(RunInterrupt)
        .where(
            RunInterrupt.id == interrupt_id,
            RunInterrupt.tenant_id == tenant,
            RunInterrupt.run_id == run_id,
            RunInterrupt.conversation_id == conversation_id,
        )
        .with_for_update()
    )
    if interrupt is None or interrupt.status != "WAITING" or interrupt.is_deleted:
        return None
    return interrupt, run.user_id
