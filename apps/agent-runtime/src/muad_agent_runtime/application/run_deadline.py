"""Absolute deadlines apply while running, waiting for input or waiting for tools.

**时钟口径（design §3.5 时间，B-235）**：绝对期限的候选预筛与逐行收尾都按 PG 服务端时钟
（`database_now`，行锁之后取值）；进程墙钟只用于计时与展示。`now` 是显式的测试注入点。
"""

from datetime import datetime
from uuid import UUID, uuid5

from muad_contracts import RunStatus
from muad_logging import get_logger
from sqlalchemy import false, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactory
from ..infrastructure.db_clock import database_now
from ..infrastructure.models.runtime import RunInterrupt, RunRecord, RunSubmission
from .adjudication.card import COMMAND_REVIEW_INTERRUPT
from .async_tools.operations import cancel_operations
from .event_tail_hub import get_event_tail_hub
from .finalization.maintenance import write_maintenance_failure
from .human_input_resolution import EXPIRED, append_human_input_resolved
from .memory_confirmation_outcome import confirmation_result_text
from .run_admission import release_admission_in
from .run_events import EventWriter
from .tool_result_receipts import lock_run_source

ACTIVE_STATUSES = (RunStatus.CREATED, RunStatus.RUNNING, RunStatus.WAITING_INPUT, RunStatus.WAITING_TOOL)

logger = get_logger(__name__)


async def expire_runs(factory: SessionFactory, *, now: datetime | None = None, limit: int = 128) -> int:
    """绝对期限到期的活跃 Run 收尾；候选与逐行判定都按 PG 时钟（`now` 仅测试注入）。"""
    async with factory() as session:
        candidates = tuple(
            await session.scalars(
                select(RunRecord)
                .where(
                    RunRecord.status.in_(ACTIVE_STATUSES),
                    RunRecord.deadline_at <= func.now(),
                    RunRecord.is_deleted == false(),
                )
                .order_by(RunRecord.deadline_at, RunRecord.id)
                .limit(limit)
            )
        )
    expired = 0
    for candidate in candidates:
        try:
            expired += await _expire_one(factory, candidate, now)
        except Exception:
            # 单行收尾失败不能拖住整批：坏行（例如会话行已被物理删除）只跳过自己，
            # 否则按 deadline 排序它永远排在最前，后面的到期 Run 一个都收不掉。
            logger.exception(
                "run_deadline_expire_failed", extra={"run_id": str(candidate.id)}
            )
    return expired


async def expire_run(
    factory: SessionFactory,
    *,
    tenant_id: str,
    run_id: UUID,
    now: datetime | None = None,
) -> bool:
    """按绝对期限收尾**一条** Run（受理边界遇到过期 Run 时复用同一收尾）。

    返回 `True` 表示本次完成了收尾；`False` 表示 Run 已不存在/不属于该租户/已不需要收尾。
    """
    async with factory() as session:
        candidate = await session.get(RunRecord, run_id)
        if (
            candidate is None
            or candidate.tenant_id != tenant_id
            or candidate.is_deleted
        ):
            return False
    return bool(await _expire_one(factory, candidate, now))


async def _expire_one(
    factory: SessionFactory, candidate: RunRecord, now: datetime | None
) -> int:
    async with factory() as session, session.begin():
        run, checkpoint = await lock_run_source(session, candidate.tenant_id, candidate)
        moment = now if now is not None else await database_now(session)
        if run.status not in ACTIVE_STATUSES or run.deadline_at is None or run.deadline_at > moment:
            return 0
        await cancel_operations(session, run, now=moment)
        run.status, run.error_code, run.error_message = (
            RunStatus.FAILED,
            "RUN_DEADLINE_EXCEEDED",
            "RUN_DEADLINE_EXCEEDED",
        )
        run.lease_owner, run.lease_until, run.end_time, run.update_time = None, None, moment, moment
        run.queue_stage = None
        # 绝对期限收尾同样释放准入份额：与终态同事务，重复扫描不再递减（CAS 幂等）。
        await release_admission_in(session, run=run)
        seq = await write_maintenance_failure(session, run, "RUN_DEADLINE_EXCEEDED")
        if checkpoint is not None:
            checkpoint.ready = False
        await _close_waits(session, run, seq, moment)
    # 提交后唤醒追尾订阅者：和其它事件写入方一致。提示失败只降级为 5s PG 补查，
    # 不影响已经提交的终态；否则正在看的 UI 只能等下一次补查/用户下次发消息才发现 Run 已失败。
    await get_event_tail_hub().publish(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        state_change=True,
    )
    return 1


async def _close_waits(session: AsyncSession, run: RunRecord, seq: int, now: datetime) -> None:
    rows = list(
        await session.scalars(
            select(RunInterrupt)
            .where(
                RunInterrupt.tenant_id == run.tenant_id,
                RunInterrupt.run_id == run.id,
                RunInterrupt.is_deleted.is_(False),
                RunInterrupt.status == "WAITING",
            )
            .with_for_update()
        )
    )
    writer = EventWriter(session)
    for row in rows:
        row.status = "CANCELLED"
        row.resolution_json = {"reason": "RUN_DEADLINE_EXCEEDED"}
        row.resolved_at = now
        row.update_time = now
        if row.interrupt_type == COMMAND_REVIEW_INTERRUPT:
            # RULE-09：人工审核到期默认拒绝，落明确 outcome，而非仅 CANCELLED 无结论。
            proposal = row.proposal_json or {}
            call_id = proposal.get("tool_call_id") if isinstance(proposal, dict) else None
            row.status = "RESOLVED"
            row.resolution_json = {
                "input": "reject",
                "raw_input": "",
                "tool_call_id": call_id,
                "reason": "RUN_DEADLINE_EXCEEDED",
            }
            # 与 HUMAN_INPUT/MEMORY 一致发 canonical 解决事件，历史/SSE 可感知“到期拒绝”。
            await writer.append(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                event_type="COMMAND_REVIEW_RESOLVED",
                payload={
                    "interrupt_id": str(row.id),
                    "tool_call_id": call_id,
                    "outcome": "reject",
                    "reason": "RUN_DEADLINE_EXCEEDED",
                },
                source_event_id=row.id,
            )
            # 再用一条普通助手消息把“超时拒绝”经公共 SSE/历史呈现：外部平台无需识别新事件类型，
            # 模型上下文也能看到这次拒绝。
            timeout_event_id = uuid5(row.id, "command-review-timeout-message")
            await writer.append(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                event_type="ASSISTANT_MESSAGE",
                payload={"text": "命令审核超时，已拒绝执行。如需继续，请重新发起并等待人工确认。"},
                event_id=timeout_event_id,
                source_event_id=timeout_event_id,
                stream_type="message.completed",
            )
        elif row.interrupt_type == "HUMAN_INPUT":
            await append_human_input_resolved(
                session,
                run,
                row,
                outcome=EXPIRED,
            )
        elif row.interrupt_type == "MEMORY_CONFIRMATION":
            text = confirmation_result_text(EXPIRED) or ""
            await writer.append(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                event_type="MEMORY_CONFIRMATION_RESOLVED",
                payload={
                    "proposal_id": str(row.id),
                    "outcome": EXPIRED,
                    "saved": False,
                    "text": text,
                    "delta": text,
                    "reason": "RUN_DEADLINE_EXCEEDED",
                },
                source_event_id=row.id,
            )
    await session.execute(update(RunSubmission).where(
        RunSubmission.tenant_id == run.tenant_id, RunSubmission.run_id == run.id,
        RunSubmission.is_deleted.is_(False), RunSubmission.status == "OPEN",
    ).values(status="CLOSED", last_seq=seq, update_time=now,
        terminal_result_json={"status": "FAILED", "error_code": run.error_code}))
