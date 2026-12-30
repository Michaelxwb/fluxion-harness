"""PostgreSQL leased result delivery; attempts are committed before network IO."""

import asyncio
import random
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

import httpx
from muad_common import SharedSettings
from muad_contracts import ControlOutboxStatus
from muad_logging import get_logger
from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..infrastructure.wakeup_hint import WakeupListener
from ..metrics import mark_loop_progress, record_loop_tick, record_outcome

logger = get_logger(__name__)
RESULT_DISPATCH_METRIC = "runtime_result_dispatch_total"


class ResultDispatchPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    timeout_sec: float = Field(default=5, gt=0)
    lease_sec: float = Field(default=30, gt=5)
    poll_sec: float = Field(default=1, gt=0)
    batch_size: int = Field(default=32, ge=1, le=1000)
    retry_base_sec: float = Field(default=1, gt=0)
    retry_cap_sec: float = Field(default=30, gt=0)
    max_attempts: int = Field(default=20, ge=1)

    @classmethod
    def from_settings(cls, settings: SharedSettings) -> "ResultDispatchPolicy":
        return cls(
            timeout_sec=settings.async_tool_dispatch_timeout_sec,
            lease_sec=settings.async_tool_dispatch_lease_sec,
            poll_sec=settings.async_tool_dispatch_poll_sec,
            batch_size=min(
                settings.async_tool_dispatch_batch_size,
                settings.worker_execution_concurrency,
                settings.egress_http_max_connections,
            ),
            retry_base_sec=settings.async_tool_dispatch_retry_base_sec,
            retry_cap_sec=settings.async_tool_dispatch_retry_cap_sec,
            max_attempts=settings.async_tool_dispatch_max_attempts,
        )


# 先按到期索引锁定一波，再取 PG 时钟授租。耗尽行在同一条语句结算，不带锁等待 HTTP。
_CLAIM = text("""
    WITH due AS MATERIALIZED (
        SELECT id, attempts >= :max_attempts AS exhausted
        FROM task.runtime_result_outbox
        WHERE status = 'PENDING' AND NOT is_deleted
          AND not_before <= statement_timestamp()
          AND (lease_until IS NULL OR lease_until <= statement_timestamp())
        ORDER BY not_before, create_time, id
        LIMIT :width FOR UPDATE SKIP LOCKED
    )
    UPDATE task.runtime_result_outbox AS o
    SET status = CASE WHEN due.exhausted THEN 'FAILED' ELSE 'PENDING' END,
        attempts = o.attempts + CASE WHEN due.exhausted THEN 0 ELSE 1 END,
        lease_owner = CASE WHEN NOT due.exhausted THEN :owner END,
        lease_until = CASE WHEN NOT due.exhausted
                           THEN clock_timestamp() + make_interval(secs => :lease_sec) END,
        last_error_code = CASE WHEN due.exhausted THEN 'RESULT_ATTEMPTS_EXHAUSTED'
                               ELSE o.last_error_code END,
        update_time = clock_timestamp()
    FROM due WHERE o.id = due.id
    RETURNING o.id, o.tenant_id, o.event_id, o.attempts, o.lease_until, o.payload_json
""")

# 同一实例可再次领取同一行。确认和拒绝共用原截止时间，等待锁期间过期也必须放弃。
_SETTLE = text("""
    WITH locked AS MATERIALIZED (
        SELECT id, lease_until FROM task.runtime_result_outbox
        WHERE id = :id AND tenant_id = :tenant AND event_id = :event
          AND lease_owner = :owner AND lease_until = :lease_until
          AND status = 'PENDING' AND NOT is_deleted FOR UPDATE
    )
    UPDATE task.runtime_result_outbox AS o
    SET status = :status, lease_owner = NULL, lease_until = NULL,
        last_error_code = :error, update_time = clock_timestamp(),
        not_before = COALESCE(clock_timestamp() + make_interval(secs => :delay), o.not_before)
    FROM locked WHERE o.id = locked.id AND locked.lease_until > clock_timestamp()
    RETURNING o.id
""")


@dataclass(frozen=True, slots=True)
class _Attempt:
    id: UUID
    tenant_id: str
    event_id: UUID
    attempts: int
    lease_until: datetime | None
    payload_json: dict[str, JsonValue]


class ResultDispatcher:
    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        client: httpx.AsyncClient,
        runtime_url: str,
        *,
        service_token: str | None = None,
        policy: ResultDispatchPolicy | None = None,
        instance_id: str | None = None,
        wakeup: WakeupListener | None = None,
    ) -> None:
        self._factory, self._client, self._url = factory, client, runtime_url.rstrip("/")
        self._token = service_token
        self._policy = policy or ResultDispatchPolicy.from_settings(SharedSettings())
        self._owner = instance_id or f"result-dispatch:{uuid4()}"
        self._wakeup = wakeup
        if self._policy.lease_sec <= self._policy.timeout_sec:
            raise ValueError("result lease must exceed HTTP timeout")

    async def run_forever(self) -> None:
        while True:
            try:
                processed = await self.run_once()
            except Exception:
                logger.exception("runtime_result_dispatch_tick_failed")
                record_outcome(RESULT_DISPATCH_METRIC, "SCAN_FAILED")
                record_loop_tick("worker.results", "failed")
            else:
                if processed == self._policy.batch_size:
                    continue
                if not processed:
                    record_loop_tick("worker.results", "ok")
            if self._wakeup is None:
                await asyncio.sleep(self._policy.poll_sec)
            else:
                await self._wakeup.wait(self._policy.poll_sec)

    async def claim(self) -> list[_Attempt]:
        async with self._factory() as session, session.begin():
            rows = await session.execute(_CLAIM, {
                "owner": self._owner,
                "lease_sec": self._policy.lease_sec,
                "max_attempts": self._policy.max_attempts,
                "width": self._policy.batch_size,
            })
            return [_Attempt(*row) for row in rows]

    async def run_once(self) -> int:
        """只取能立即发送的一波。以领取开始计时，保守扣除取连接、领取和提交的开销。"""
        deadline = asyncio.get_running_loop().time() + self._policy.lease_sec
        rows = await self.claim()
        if rows:
            mark_loop_progress("worker.results")
            async with asyncio.TaskGroup() as group:
                for row in rows:
                    group.create_task(self._dispatch(row, deadline), name="worker.result_send")
        return len(rows)

    async def _dispatch(self, row: _Attempt, deadline: float) -> None:
        if row.lease_until is None:
            self._alert(row, "RESULT_ATTEMPTS_EXHAUSTED")
            record_loop_tick("worker.results", "failed")
            return
        try:
            error, deterministic = await self._send(row, deadline)
            applied = await self._settle(row, error, deterministic)
        except Exception:
            # 一项落库失败保留原租约，待到期重放同一事件。停机取消仍由 TaskGroup 传播。
            logger.exception("runtime_result_dispatch_item_failed")
            record_outcome(RESULT_DISPATCH_METRIC, "ITEM_FAILED")
            record_loop_tick("worker.results", "failed")
        else:
            record_loop_tick("worker.results", "ok" if applied and error is None else "failed")

    async def _send(self, row: _Attempt, deadline: float) -> tuple[str | None, bool]:
        headers = {"X-Tenant-Id": row.tenant_id, "Idempotency-Key": f"task-result:{row.event_id}"}
        if self._token:
            headers["X-Internal-Service"] = self._token
        timeout = min(self._policy.timeout_sec, deadline - asyncio.get_running_loop().time())
        if timeout <= 0:
            return "RESULT_LEASE_BUDGET_EXPIRED", False
        try:
            async with asyncio.timeout(timeout):
                response = await self._client.post(
                    self._url + "/internal/tool-results",
                    json=row.payload_json,
                    headers=headers,
                    timeout=timeout,
                )
        except (TimeoutError, httpx.HTTPError):
            return "RESULT_TRANSPORT_ERROR", False
        if 400 <= response.status_code < 500:
            return f"RESULT_HTTP_{response.status_code}", True
        if not 200 <= response.status_code < 300:
            return "RESULT_HTTP_RETRY", False
        try:
            envelope = response.json()
        except ValueError:
            return "RESULT_ACK_INVALID", False
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if (
            not isinstance(data, dict)
            or data.get("persisted") is not True
            or data.get("event_id") != str(row.event_id)
        ):
            return "RESULT_ACK_INVALID", False
        return None, False

    async def _settle(self, row: _Attempt, error: str | None, deterministic: bool) -> bool:
        status = ControlOutboxStatus.SENT
        delay = None
        if error is not None:
            if deterministic or row.attempts >= self._policy.max_attempts:
                status = ControlOutboxStatus.FAILED
            else:
                status = ControlOutboxStatus.PENDING
                backoff = self._policy.retry_base_sec * 2 ** min(row.attempts - 1, 20)
                delay = min(self._policy.retry_cap_sec, backoff) * random.uniform(0.8, 1.2)
        async with self._factory() as session, session.begin():
            changed = await session.scalar(_SETTLE, {
                "id": row.id,
                "tenant": row.tenant_id,
                "event": row.event_id,
                "owner": self._owner,
                "lease_until": row.lease_until,
                "status": status.value,
                "error": error,
                "delay": delay,
            })
        if changed is None:
            record_outcome(RESULT_DISPATCH_METRIC, "LEASE_LOST")
            return False
        if error is None:
            record_outcome(RESULT_DISPATCH_METRIC, "SENT")
        elif status is ControlOutboxStatus.FAILED:
            self._alert(row, error)
        else:
            logger.warning(
                "runtime_result_dispatch_retry", extra={"error_code": error, "attempt": row.attempts}
            )
            record_outcome(RESULT_DISPATCH_METRIC, "RETRY")
        return True

    @staticmethod
    def _alert(row: _Attempt, error: str) -> None:
        logger.error("runtime_result_dispatch_failed", extra={"error_code": error, "attempt": row.attempts})
        record_outcome(RESULT_DISPATCH_METRIC, "FAILED")
