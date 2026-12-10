"""Conversation → Run → Interrupt locks and post-lock absolute deadline fences."""

from datetime import datetime
from uuid import UUID

from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import RunStatus
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db_clock import database_now
from ..infrastructure.models.runtime import Conversation, RunInterrupt, RunRecord
from .adjudication.card import COMMAND_REVIEW_INTERRUPT, normalize_decision
from .human_input_parser import (
    HumanInputInvalid,
    ParsedHumanInput,
    human_input_closed_data,
    human_input_invalid_data,
    options_of,
    parse_human_input,
)
from .human_input_resolution import ANSWERED, append_human_input_resolved
from .run_admission import QUEUE_STAGE_WAITING_RUNTIME


def ensure_human_resume(
    run: RunRecord, now: datetime, *, human_input_pending: bool = False
) -> None:
    if run.status != RunStatus.WAITING_INPUT or run.cancel_requested:
        raise AppError(ErrorCode.RUN_BUSY)
    if run.deadline_at is None or run.deadline_at <= now:
        if human_input_pending:
            raise AppError(ErrorCode.HUMAN_INPUT_CLOSED, data={"reason": "EXPIRED"})
        raise AppError(ErrorCode.MEMORY_CONFIRMATION_EXPIRED)


async def lock_human_resume(session: AsyncSession, run: RunRecord) -> list[RunInterrupt]:
    """锁定该 Run 的**全部**中断：终态的记忆提议也要进入 `prepare_confirmation` 的裁决。

    只锁 WAITING 会让「被撤销/已过期提议」的确认静默降级成普通消息；把终态行一并锁住，
    确认路径才能对它显式拒绝（`MEMORY_CONFIRMATION_EXPIRED`）且与撤销方互斥。
    """
    owned = await session.scalar(
        select(Conversation.id)
        .where(
            Conversation.id == run.conversation_id,
            Conversation.tenant_id == run.tenant_id,
            Conversation.user_id == run.user_id,
            Conversation.is_deleted.is_(False),
        )
        .with_for_update()
    )
    if owned is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    locked = await session.scalar(
        select(RunRecord)
        .where(
            RunRecord.id == run.id,
            RunRecord.tenant_id == run.tenant_id,
            RunRecord.conversation_id == run.conversation_id,
            RunRecord.user_id == run.user_id,
            RunRecord.is_deleted.is_(False),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    locked_interrupts = list(
        await session.scalars(
            select(RunInterrupt)
            .where(
                RunInterrupt.tenant_id == run.tenant_id,
                RunInterrupt.run_id == run.id,
                RunInterrupt.conversation_id == run.conversation_id,
                RunInterrupt.is_deleted.is_(False),
            )
            .order_by(RunInterrupt.id)
            .with_for_update()
        )
    )
    ensure_human_resume(
        locked,
        await database_now(session),
        human_input_pending=any(
            row.interrupt_type == "HUMAN_INPUT" and row.status == "WAITING"
            for row in locked_interrupts
        ),
    )
    return locked_interrupts


async def transition_human_resume(session: AsyncSession, run: RunRecord) -> None:
    now = await database_now(session)
    ensure_human_resume(run, now)
    deadline_at = run.deadline_at
    if deadline_at is None:  # ensure_human_resume 已保证；这里只做静态类型收窄
        raise AppError(ErrorCode.MEMORY_CONFIRMATION_EXPIRED)
    changed = await session.scalar(
        update(RunRecord)
        .where(
            RunRecord.id == run.id,
            RunRecord.tenant_id == run.tenant_id,
            RunRecord.is_deleted.is_(False),
            RunRecord.status == RunStatus.WAITING_INPUT,
            RunRecord.cancel_requested.is_(False),
            RunRecord.deadline_at > now,
        )
        .values(
            status=RunStatus.CREATED,
            lease_owner=None,
            lease_until=None,
            update_time=now,
            # human resume 回到"等待运行时领取"的排队态：排队投影必须重新有效，否则受理回执
            # 的 `execution_status` 投影会因缺少排队窗口而抛错（Run 已通过绝对期限复核，
            # 这里直接用该绝对期限作为排队上界，不另造新的等待预算）。
            queue_stage=QUEUE_STAGE_WAITING_RUNTIME,
            queued_at=now,
            queue_deadline_at=deadline_at,
        )
        .returning(RunRecord.id)
    )
    if changed is None:
        raise AppError(ErrorCode.RUN_BUSY)
    # 同一 Session 内的对象仍带旧投影：续跑受理回执直接用它投影，必须同步为落库事实。
    run.status = RunStatus.CREATED
    run.lease_owner = None
    run.lease_until = None
    run.update_time = now
    run.queue_stage = QUEUE_STAGE_WAITING_RUNTIME
    run.queued_at = now
    run.queue_deadline_at = deadline_at


async def resolve_generic_interrupts(
    session: AsyncSession,
    run: RunRecord,
    rows: list[RunInterrupt],
    text: str,
    *,
    submission_id: UUID | None = None,
    accept_option_ids: bool = False,
) -> None:
    now = await database_now(session)
    for row in rows:
        if row.status != "WAITING":
            continue
        if row.interrupt_type == "MEMORY_CONFIRMATION":
            raise RuntimeError("memory confirmation must use the dedicated dispatcher")
        if row.interrupt_type == COMMAND_REVIEW_INTERRUPT:
            # review 人工卡：显式校验 approve/reject，非法 input 一律视为拒绝（design §3.4.3）。
            decision = normalize_decision(text)
            if row.expires_at is not None and row.expires_at <= now:
                decision = "reject"
            row.status, row.resolved_at, row.update_time = "RESOLVED", now, now
            proposal = row.proposal_json or {}
            resolved_payload: dict[str, object] = {"input": decision, "raw_input": text}
            call_id = proposal.get("tool_call_id") if isinstance(proposal, dict) else None
            if isinstance(call_id, str) and call_id:
                # 带出被裁决命令的 tool_call_id，供恢复时回填 checkpoint 的 review_outcome。
                resolved_payload["tool_call_id"] = call_id
            row.resolution_json = resolved_payload
            continue
        if row.expires_at is not None and row.expires_at <= now:
            raise AppError(
                ErrorCode.HUMAN_INPUT_CLOSED,
                data=human_input_closed_data(row, "EXPIRED"),
            )
        options = options_of(row.options_json)
        meta = row.proposal_json or {}
        try:
            parsed = parse_human_input(
                text,
                options,
                allow_custom=bool(meta.get("allow_custom")),
                multi_select=bool(meta.get("multi_select")),
                accept_option_ids=accept_option_ids,
            )
            answer_text = text
        except HumanInputInvalid as exc:
            # 普通提问宽松消费：任何非空文本都是回答，标记 free_text 让模型
            # 结合题干解释，而不是当成与选项无关的字面量。
            if not text.strip():
                raise AppError(
                    ErrorCode.HUMAN_INPUT_INVALID,
                    data=human_input_invalid_data(row),
                ) from exc
            parsed = ParsedHumanInput(custom=(text.strip(),), free_text=True)
            answer_text = text
        selections = [
            {"number": item.number, "id": item.id, "label": item.label}
            for item in parsed.selections
        ]
        custom = list(parsed.custom)
        row.status, row.resolved_at, row.update_time = "RESOLVED", now, now
        resolution: dict[str, object] = {
            "input": answer_text,
            "selections": selections,
        }
        if custom:
            resolution["custom"] = custom
        row.resolution_json = resolution
        await append_human_input_resolved(
            session,
            run,
            row,
            outcome=ANSWERED,
            selections=selections,
            custom=custom,
            input_text=answer_text,
            free_text=parsed.free_text,
            submission_id=submission_id,
        )
