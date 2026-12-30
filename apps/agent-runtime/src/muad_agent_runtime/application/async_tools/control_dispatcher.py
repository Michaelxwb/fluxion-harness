"""Leased, bounded control delivery. No business lock spans an HTTP request."""

import asyncio
import random
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
from muad_api.context import TRACE_CORRELATION_FIELDS, context_scope, current_trace_id
from muad_common import SharedSettings
from muad_contracts import (
    CompletionMode,
    ControlCommand,
    ControlOutboxStatus,
    OperationErrorPhase,
    OperationStatus,
    TaskStatus,
)
from muad_logging import get_logger
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter
from sqlalchemy import DateTime, func, literal, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from ...infrastructure.models.async_tools import ToolControlOutbox, ToolOperation
from ...infrastructure.models.runtime import RunRecord
from ...metrics import RUNTIME_MAINTENANCE_METRIC, record_outcome
from ..run_events import EventWriter
from ..tool_result_receipts import OP_TERMINAL, RUN_TERMINAL, lock_run_source
from ..worker_errors import error_catalog
from .operations import SUBMISSION_UNCONFIRMED, add_cancel_command

logger = get_logger(__name__)
METRIC = "tool_control_dispatch_total"
JSON_OBJECT = TypeAdapter(dict[str, JsonValue])


type FailureAction = Literal["retry", "stop", "rejected"]


class ControlDispatchPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    timeout_sec: float = Field(default=5, gt=0)
    lease_sec: float = Field(default=30, gt=5)
    poll_sec: float = Field(default=1, gt=0)
    batch_size: int = Field(default=32, ge=1, le=1000)
    retry_base_sec: float = Field(default=1, gt=0)
    retry_cap_sec: float = Field(default=30, gt=0)
    max_attempts: int = Field(default=20, ge=1)

    @classmethod
    def from_settings(cls, settings: SharedSettings) -> "ControlDispatchPolicy":
        return cls(**{key: getattr(settings, f"async_tool_dispatch_{key}") for key in cls.model_fields})


def _owner_body(operation: ToolOperation) -> dict[str, str]:
    """取消命令的 owner 与 operation 行同源：线协议不接受调用方另声明一个归属。"""
    if operation.run_id is not None:
        return {"kind": "RUN", "run_id": str(operation.run_id)}
    return {"kind": "TASK", "task_execution_id": str(operation.owner_task_execution_id)}


def _worker_rejection(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    code = payload.get("code") if isinstance(payload, dict) else None
    catalog = error_catalog()
    if isinstance(code, str) and catalog.has(code) and catalog.spec(code).http_status == response.status_code:
        return code
    return None


class ControlDispatcher:
    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        client: httpx.AsyncClient,
        worker_url: str,
        *,
        service_token: str | None = None,
        policy: ControlDispatchPolicy | None = None,
        instance_id: str | None = None,
        wakeup: Any = None,
    ) -> None:
        self._factory, self._client, self._url = factory, client, worker_url.rstrip("/")
        self._token, self._policy = service_token, policy or ControlDispatchPolicy()
        self._owner = instance_id or f"control:{uuid4()}"
        self._wakeup = wakeup
        self._cursor: tuple[datetime, datetime, UUID] | None = None
        if self._policy.lease_sec <= self._policy.timeout_sec:
            raise ValueError("control lease must exceed HTTP timeout")

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "failed", {"loop": "control"})
                logger.exception("tool_control_dispatch_tick_failed")
                record_outcome(METRIC, "SCAN_FAILED")
            else:
                record_outcome(RUNTIME_MAINTENANCE_METRIC, "ok", {"loop": "control"})
            if self._wakeup is None:
                await asyncio.sleep(self._policy.poll_sec)
            else:
                await self._wakeup.wait(self._policy.poll_sec, topic="control")

    @staticmethod
    def _now_expr(now: datetime | None) -> ColumnElement[datetime]:
        return (
            func.statement_timestamp()
            if now is None
            else literal(now, type_=DateTime(timezone=True))
        )

    def lease_command(self, row: ToolControlOutbox, moment: datetime) -> None:
        """在写入新命令或锁定待发送命令的事务内预留一次发送。"""
        if row.attempts < self._policy.max_attempts:
            row.attempts += 1
        else:
            row.last_error_code = "CONTROL_ATTEMPTS_EXHAUSTED"
        row.lease_owner = self._owner
        row.lease_until = moment + timedelta(seconds=self._policy.lease_sec)
        row.update_time = moment

    async def claim(
        self, now: datetime | None = None, operation_id: UUID | None = None
    ) -> list[ToolControlOutbox]:
        async with self._factory() as session, session.begin():
            selected = await self._candidates(session, now, operation_id)
            if not selected and operation_id is None:
                # 空批只清 cursor，本轮不再二次扫描；下一 tick 从头开始。
                self._cursor = None
                return []
            rows: list[ToolControlOutbox] = []
            for row, moment in selected:
                self.lease_command(row, moment)
                rows.append(row)
            if rows and operation_id is None:
                last = rows[-1]
                self._cursor = (last.not_before, last.create_time, last.id)
            await session.flush()
            for row in rows:
                session.expunge(row)
        return rows

    async def _candidates(
        self, session: AsyncSession, now: datetime | None, operation_id: UUID | None
    ) -> list[tuple[ToolControlOutbox, datetime]]:
        ordering = (ToolControlOutbox.not_before, ToolControlOutbox.create_time, ToolControlOutbox.id)
        now_expr = self._now_expr(now)
        conditions = [
            ToolControlOutbox.status == ControlOutboxStatus.PENDING,
            ToolControlOutbox.is_deleted.is_(False),
            ToolControlOutbox.not_before <= now_expr,
            or_(ToolControlOutbox.lease_until.is_(None), ToolControlOutbox.lease_until <= now_expr),
        ]
        if operation_id is not None:
            conditions.append(ToolControlOutbox.operation_id == operation_id)
        elif self._cursor is not None:
            conditions.append(tuple_(*ordering) > self._cursor)
        result = await session.execute(
            select(ToolControlOutbox, now_expr.label("moment"))
            .where(*conditions)
            .order_by(*ordering)
            .limit(self._policy.batch_size)
            .with_for_update(skip_locked=True)
        )
        return [(row, moment) for row, moment in result.all()]

    async def run_once(self, *, now: datetime | None = None) -> int:
        rows = await self.claim(now)
        for row in rows:
            await self._dispatch(row, now)
        return len(rows)

    async def dispatch_operation(self, operation_id: UUID, *, claim: ToolControlOutbox | None = None) -> None:
        if claim is not None:
            if claim.operation_id != operation_id or claim.lease_owner != self._owner:
                raise ValueError("control claim does not belong to this dispatcher and operation")
            await self._dispatch(claim, None)
            return
        for row in await self.claim(operation_id=operation_id):
            await self._dispatch(row, None)

    async def _dispatch(self, row: ToolControlOutbox, now: datetime | None) -> None:
        if row.last_error_code == "CONTROL_ATTEMPTS_EXHAUSTED":
            await self._complete(row, None, "CONTROL_ATTEMPTS_EXHAUSTED", "stop", now)
            return
        async with self._factory() as session:
            operation = await session.scalar(
                select(ToolOperation).where(
                    ToolOperation.id == row.operation_id,
                    ToolOperation.tenant_id == row.tenant_id,
                    ToolOperation.is_deleted.is_(False),
                )
            )
            if operation is None:
                raise RuntimeError("control command has no operation")
            if operation.run_id is None and row.command == ControlCommand.SUBMIT:
                # Task owner 的提交不是“Runtime 建 Task”：Worker 自己持有执行，Runtime 只发取消。
                raise RuntimeError("task-owned operations have no submit command")
            run = (
                None
                if operation.run_id is None
                else (
                    await session.scalars(
                        select(RunRecord).where(
                            RunRecord.id == operation.run_id,
                            RunRecord.tenant_id == row.tenant_id,
                            RunRecord.is_deleted.is_(False),
                        )
                    )
                ).one()
            )
            session.expunge(operation)
        if row.command == ControlCommand.SUBMIT and (
            operation.cancel_requested or operation.status in OP_TERMINAL
        ):
            await self._complete(row, None, "SUBMISSION_ABANDONED", "stop", now)
            return
        fields = {name: "" for name in TRACE_CORRELATION_FIELDS}
        if run is not None:
            fields.update(trace_id=run.trace_id, run_id=str(run.id), conversation_id=str(run.conversation_id),
                platform_user_id=str(run.user_id), tool_call_id=operation.source_tool_call_id,
                task_id=str(operation.task_id or ""), snapshot_id=str(run.snapshot_id or ""))
        else:
            fields.update(tool_call_id=operation.source_tool_call_id, task_id=str(operation.task_id or ""))
        with context_scope(tenant_id=row.tenant_id, caller_service="agent-runtime", **fields):
            data, error, action = await self._send(row, operation)
            await self._complete(row, data, error, action, now)

    async def _send(
        self, row: ToolControlOutbox, operation: ToolOperation
    ) -> tuple[dict[str, JsonValue] | None, str | None, FailureAction | None]:
        submit = row.command == ControlCommand.SUBMIT
        path = "/internal/tasks" if submit else f"/internal/runtime-operations/{operation.id}/cancel"
        body = (
            operation.submission_json
            if submit
            else {
                "owner": _owner_body(operation),
                "source_tool_call_id": operation.source_tool_call_id,
                "actor_user_id": str(operation.actor_user_id),
            }
        )
        headers = {
            "X-Tenant-Id": row.tenant_id,
            "X-Actor-User-Id": str(operation.actor_user_id),
            "X-Trace-Id": current_trace_id(),
            "Idempotency-Key": f"runtime-op:{operation.id}:{'submit' if submit else 'cancel'}",
        }
        if self._token:
            headers["X-Internal-Service"] = self._token
        try:
            response = await self._client.post(
                self._url + path, json=body, headers=headers, timeout=self._policy.timeout_sec
            )
        except httpx.HTTPError:
            return None, "CONTROL_TRANSPORT_ERROR", "retry"
        if response.status_code >= 500:
            return None, "CONTROL_HTTP_RETRY", "retry"
        if 400 <= response.status_code < 500:
            # Only the first dispatch can rule out admission on an earlier attempt.
            if submit and row.attempts == 1:
                rejection = _worker_rejection(response)
                if rejection is not None:
                    return None, rejection, "rejected"
            return None, f"CONTROL_HTTP_{response.status_code}", "stop"
        try:
            envelope = response.json()
            data = JSON_OBJECT.validate_python(envelope["data"])
            if not 200 <= response.status_code < 300 or not self._valid_ack(data, operation, submit):
                return None, "CONTROL_ACK_INVALID", "retry"
        except (ValueError, KeyError, TypeError):
            return None, "CONTROL_ACK_INVALID", "retry"
        return data, None, None

    @staticmethod
    def _valid_ack(data: dict[str, JsonValue], operation: ToolOperation, submit: bool) -> bool:
        if not submit:
            return data.get("operation_id") == str(operation.id) and data.get("cancel_recorded") is True
        try:
            task_id = UUID(str(data.get("task_id")))
            TaskStatus(str(data.get("status")))
        except ValueError:
            return False
        return (
            data.get("source_run_id") == str(operation.run_id)
            and data.get("actor_user_id") == str(operation.actor_user_id)
            and data.get("source_operation_id") == str(operation.id)
            and data.get("source_tool_call_id") == operation.source_tool_call_id
            and data.get("snapshot_hash") == operation.task_snapshot_hash
            and (operation.task_id is None or operation.task_id == task_id)
        )

    async def _locked(
        self, session: AsyncSession, claim: ToolControlOutbox, now: datetime | None
    ) -> tuple[RunRecord | None, ToolOperation, ToolControlOutbox, datetime] | None:
        source = await session.scalar(
            select(ToolOperation).where(
                ToolOperation.id == claim.operation_id,
                ToolOperation.tenant_id == claim.tenant_id,
                ToolOperation.is_deleted.is_(False),
            )
        )
        if source is None:
            raise RuntimeError("control source disappeared")
        run = await session.scalar(
            select(RunRecord).where(
                RunRecord.id == source.run_id,
                RunRecord.tenant_id == claim.tenant_id,
                RunRecord.is_deleted.is_(False),
            )
        )
        if run is not None:
            run, _ = await lock_run_source(session, claim.tenant_id, run)
        elif source.run_id is not None:
            raise RuntimeError("control Run disappeared")
        operation = (
            await session.scalars(
                select(ToolOperation)
                .where(
                    ToolOperation.id == source.id,
                    ToolOperation.tenant_id == claim.tenant_id,
                    ToolOperation.is_deleted.is_(False),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one()
        now_expr = self._now_expr(now)
        result = await session.execute(
            select(ToolControlOutbox, now_expr.label("moment"))
            .where(
                ToolControlOutbox.id == claim.id,
                ToolControlOutbox.tenant_id == claim.tenant_id,
                ToolControlOutbox.is_deleted.is_(False),
                ToolControlOutbox.status == ControlOutboxStatus.PENDING,
                ToolControlOutbox.lease_owner == self._owner,
                ToolControlOutbox.lease_until == claim.lease_until,
                ToolControlOutbox.lease_until > now_expr,
            )
            .with_for_update()
            .limit(1)
        )
        found = result.one_or_none()
        return (run, operation, found[0], found[1]) if found is not None else None

    async def _complete(
        self,
        claim: ToolControlOutbox,
        data: dict[str, JsonValue] | None,
        error: str | None,
        action: FailureAction | None,
        now: datetime | None,
    ) -> None:
        async with self._factory() as session, session.begin():
            locked = await self._locked(session, claim, now)
            if locked is None:
                return
            run, operation, row, moment = locked
            submit = row.command == ControlCommand.SUBMIT
            if submit and run is None:
                raise RuntimeError("task-owned operations have no submit command")
            row.lease_owner, row.lease_until, row.update_time = None, None, moment
            if error is None and data is not None:
                row.status, row.last_error_code = ControlOutboxStatus.SENT, None
                if submit:
                    assert run is not None
                    await _admit(session, run, operation, data, moment)
                record_outcome(METRIC, "SENT")
            elif action in ("stop", "rejected") or row.attempts >= self._policy.max_attempts:
                row.status, row.last_error_code = ControlOutboxStatus.FAILED, error
                if submit and operation.status not in OP_TERMINAL:
                    assert run is not None
                    assert error is not None
                    await _fail_submission(
                        session, run, operation, error, moment, rejected=action == "rejected"
                    )
                logger.error(
                    "tool_control_dispatch_failed", extra={"command": row.command.value, "error_code": error}
                )
                record_outcome(METRIC, "FAILED")
            else:
                delay = min(
                    self._policy.retry_cap_sec, self._policy.retry_base_sec * 2 ** min(row.attempts - 1, 20)
                )
                row.not_before, row.last_error_code = (
                    moment + timedelta(seconds=delay * random.uniform(0.8, 1.2)),
                    error,
                )
                logger.warning(
                    "tool_control_dispatch_retry", extra={"command": row.command.value, "error_code": error}
                )
                record_outcome(METRIC, "RETRY")

    @staticmethod
    def report_pending_timeout() -> None:
        logger.warning("tool_admission_wait_expired")
        record_outcome(METRIC, "ADMISSION_PENDING")


def admission_stream_type(*, late: bool, completion_mode: CompletionMode) -> str:
    """Canonical stream type for an admitted async operation.

    Only ``DETACH`` hands the turn to the background task and therefore uses
    the IM ``task.accepted`` fixed receipt.  ``JOIN`` keeps streaming.
    """
    if late:
        return "tool.result.late"
    return "task.accepted" if completion_mode is CompletionMode.DETACH else "tool.submitted"


async def _admit(
    session: AsyncSession, run: RunRecord, operation: ToolOperation, data: dict[str, JsonValue], now: datetime
) -> None:
    task_id = UUID(str(data["task_id"]))
    if operation.task_id is not None and operation.task_id != task_id:
        raise ValueError("admission task binding changed")
    late = (
        operation.cancel_requested
        or operation.status in OP_TERMINAL
        or run.cancel_requested
        or run.status in RUN_TERMINAL
    )
    operation.task_id, operation.submitted_at, operation.update_time = task_id, now, now
    if late:
        operation.status = OperationStatus.LATE
        await add_cancel_command(session, operation, now)
    elif operation.status == OperationStatus.SUBMIT_PENDING:
        operation.status = OperationStatus.SUBMITTED
    await EventWriter(session).append(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        event_type="BACKGROUND_RESULT_LATE" if late else "TOOL_TASK_ACCEPTED",
        # DETACH 是本轮把任务交出去：IM 用固定回执收尾，终态由持久投递链发送。
        # JOIN 仍在等待结果，继续走 tool.submitted，不能被提前 finalize。
        stream_type=admission_stream_type(
            late=late, completion_mode=operation.completion_mode
        ),
        source_event_id=uuid5(NAMESPACE_URL, f"muad:tool-operation:{operation.id}:admission"),
        payload={
            "event_version": 1,
            "operation_id": str(operation.id),
            "task_id": str(task_id),
            "source_tool_call_id": operation.source_tool_call_id,
            "task_status": data["status"],
            "completion_mode": operation.completion_mode.value,
        },
    )


async def _fail_submission(
    session: AsyncSession, run: RunRecord, operation: ToolOperation, error: str, now: datetime,
    *, rejected: bool,
) -> None:
    operation.status, operation.error_phase = OperationStatus.FAILED, OperationErrorPhase.SUBMIT
    operation.error_code = error if rejected else SUBMISSION_UNCONFIRMED
    operation.completed_at, operation.update_time = now, now
    if not rejected:
        await add_cancel_command(session, operation, now)
    await EventWriter(session).append(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        event_type="TOOL_SUBMISSION_FAILED",
        stream_type="tool.submission.failed",
        source_event_id=uuid5(NAMESPACE_URL, f"muad:tool-operation:{operation.id}:submission-failed"),
        payload={
            "event_version": 1,
            "operation_id": str(operation.id),
            "source_tool_call_id": operation.source_tool_call_id,
            "error_phase": "SUBMIT",
            "error_code": operation.error_code,
            "cause": error,
            "task_id": None,
        },
    )
    from ...infrastructure.models.async_tools import RunContinuation

    continuation = await session.scalar(
        select(RunContinuation).where(
            RunContinuation.run_id == run.id,
            RunContinuation.tenant_id == run.tenant_id,
            RunContinuation.is_deleted.is_(False),
        )
    )
    if continuation is not None:
        continuation.ready, continuation.update_time = True, now
