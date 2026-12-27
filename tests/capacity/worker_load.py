"""用真实计划准入预置 AGENTIC 积压。实际执行、扫描和配额仍由 Worker 负责。"""

from __future__ import annotations

import time
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from muad_agent_worker.application.schedule_admission import RevisionDelivery
from muad_agent_worker.infrastructure.models.task import TaskExecution, TaskSchedule, TaskScheduleRevision
from muad_agent_worker.infrastructure.platform_settings_client import ConsolePlatformSettingsClient
from muad_agent_worker.scheduler.client import ConsoleResolveClient
from muad_agent_worker.scheduler.service import DueSchedule, SchedulerLoop
from muad_common import SharedSettings
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker, create_async_engine

from scripts.probe_runtime_pg import pg_connection


@dataclass(frozen=True, slots=True)
class Batch:
    ids: tuple[uuid.UUID, ...]
    due: datetime
    start: float
    backlog: bool


@dataclass(frozen=True, slots=True)
class TaskResult:
    execution_id: uuid.UUID | None
    status: str | None
    skip_reason: str | None
    attempt: int | None
    claim_ms: float | None
    finished_ms: float | None
    matched: bool | None


@dataclass(frozen=True, slots=True)
class WorkerLoad:
    database_url: str = field(repr=False)
    redis_url: str = field(repr=False)
    console_url: str
    token: str = field(repr=False)
    tenant: str
    agent: uuid.UUID

    async def prepare(self, owners: Sequence[uuid.UUID], *, backlog: bool, lead_sec: float) -> Batch:
        if not owners or lead_sec <= 0:
            raise ValueError("计划必须非空，并预留开窗时间")
        engine = create_async_engine(self.database_url)
        try:
            async with engine.begin() as conn:
                sessions = async_sessionmaker(
                    conn, expire_on_commit=False, join_transaction_mode="create_savepoint",
                )
                now = await _clock(conn)
                due = now if backlog else now + timedelta(seconds=lead_sec)
                async with sessions() as session, session.begin():
                    items = await self._schedules(session, owners, due)
                ids = tuple(item.id for item in items)
                if backlog:
                    await self._admit(sessions, items, now)
                    due = await _clock(conn) + timedelta(seconds=lead_sec)
                    queued = await conn.execute(
                        update(TaskExecution).where(
                            TaskExecution.tenant_id == self.tenant, TaskExecution.schedule_id.in_(ids),
                            TaskExecution.status == "QUEUED", TaskExecution.is_deleted.is_(False),
                            TaskExecution.parent_id.is_(None),
                        ).values(not_before=due).returning(TaskExecution.schedule_id)
                    )
                    if Counter(queued.scalars()) != Counter(ids):
                        raise ValueError("积压预置未覆盖所有计划")
                start = time.monotonic() + (due - await _clock(conn)).total_seconds()
                if start <= time.monotonic():
                    raise ValueError("首批任务已到期，必须重新预置")
            return Batch(ids, due, start, backlog)
        finally:
            await engine.dispose()

    async def _schedules(
        self, session: AsyncSession, owners: Sequence[uuid.UUID], due: datetime,
    ) -> list[DueSchedule]:
        plans = [
            TaskSchedule(id=uuid.uuid4(), tenant_id=self.tenant, agent_id=self.agent,
                         owner_user_id=user, name="capacity", created_by=user, next_fire_at=due)
            for user in owners
        ]
        session.add_all(plans)
        await session.flush()
        candidates = []
        for plan in plans:
            rev = TaskScheduleRevision(
                id=uuid.uuid4(), tenant_id=self.tenant, schedule_id=plan.id, revision_no=1, mode="AGENTIC",
                instruction_raw="ping", normalized_goal="ping", recurrence_kind="ONCE",
                run_at=due, timezone="Asia/Shanghai", created_by=plan.owner_user_id,
                payload_kind="AGENT_TURN", payload_json={
                    "kind": "AGENT_TURN", "prompt": "Please respond with pong.", "tools_allow": [],
                },
            )
            session.add(rev)
            candidates.append(DueSchedule(
                plan.id, self.tenant, self.agent, plan.owner_user_id, rev.id, due, 0,
                scope=RevisionDelivery(rev, None, False),
            ))
        await session.flush()
        for plan, candidate in zip(plans, candidates, strict=True):
            plan.current_revision_id = candidate.current_revision_id
        return candidates

    async def _admit(
        self, sessions: async_sessionmaker[AsyncSession], items: list[DueSchedule], now: datetime,
    ) -> None:
        settings = SharedSettings(
            database_url=self.database_url, redis_url=self.redis_url, sandbox_mode="bwrap",
        )
        async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
            loop = SchedulerLoop(
                sessions, ConsoleResolveClient(self.console_url, client, service_token=self.token),
                settings=settings, settings_client=ConsolePlatformSettingsClient(
                    self.console_url, service_token=self.token, client=client,
                ),
            )
            prepared, failed, invalid = await loop._prepare_batch(items, now, {}, set())
            if failed or invalid:
                raise ValueError("计划预检失败")
            async with sessions() as session, session.begin():
                skips = await loop._precheck_prepared(prepared, session=session)
                claimed = await loop._claim_required(prepared, skips, now, session=session)
            if len(claimed) != len(items) or any(skips.values()):
                raise ValueError("准入或配额不足，整批回滚")
            for item in claimed:
                outcome = await loop._process_prepared(item, now)
                if outcome is None or outcome.execution_id is None:
                    raise ValueError("准入失败，整批回滚")

    async def results(self, batch: Batch, *, expected: str = "pong") -> tuple[TaskResult, ...]:
        """闭窗后按原顺序对账，保留没有触发记录、因配额跳过及所有失败。"""
        async with pg_connection(self.database_url) as conn:
            rows = await conn.fetch(
                """SELECT e.id AS execution_id, e.status, f.skip_reason, e.attempt,
                          (extract(epoch FROM e.started_at-$3::timestamptz)*1000)::float8 AS claim_ms,
                          (extract(epoch FROM e.finished_at-$3::timestamptz)*1000)::float8 AS finished_ms,
                          e.result_json->>'text'=$4 AS matched
                     FROM unnest($2::uuid[]) WITH ORDINALITY AS slots(id, idx)
                     LEFT JOIN task.schedule_fire f ON f.tenant_id=$1 AND f.schedule_id=slots.id
                          AND NOT f.is_deleted
                     LEFT JOIN task.task_execution e ON e.tenant_id=f.tenant_id AND e.id=f.execution_id
                          AND e.schedule_id=slots.id AND NOT e.is_deleted AND e.parent_id IS NULL
                    ORDER BY slots.idx""",
                self.tenant, list(batch.ids), batch.due, expected,
            )
        if len(rows) != len(batch.ids):
            raise ValueError("存在重复计划触发")
        return tuple(TaskResult(**dict(row)) for row in rows)


async def _clock(conn: AsyncConnection) -> datetime:
    now = await conn.scalar(select(func.clock_timestamp()))
    if not isinstance(now, datetime):
        raise ValueError("无法取得数据库时钟")
    return now
