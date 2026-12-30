"""Runtime 容量/队列指标快照（TASK-005 S-13 / B-01）。

只读真实持久事实与进程内准入闸门，不做估算：

- `runtime_queue_depth{stage}`：本租户仍在初始排队（WAITING_RUNTIME/WAITING_MODEL）的 Run 数；
- `runtime_oldest_queue_age_seconds{stage}`：最老排队 Run 的等待秒数（PG `statement_timestamp()` 计算）；
- `runtime_execution_inflight`：已离开队列、正在执行的 Run 数；
- `runtime_open_runs`：非终态 Run 总数；
- `runtime_memory_job_queue{state}`：memory consolidation 的 PENDING/RUNNING/RETRY；
- `runtime_admission_inflight/waiting`：本进程准入闸门的在飞/排队数。

这些值让 HPA 与运维能按**队列**而不是只看 CPU 扩缩；没有流量时目录仍由 `metrics.CATALOG`
声明。采样失败只留警告并继续下一拍，不杀死维护循环。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Final

import sqlalchemy as sa
from muad_common.db_counters import db_stage_scope
from muad_logging import get_logger
from sqlalchemy import func, select

from ..infrastructure.db import SessionFactory
from ..infrastructure.models.runtime import MemoryConsolidationJob, RunRecord
from ..metrics import (
    ADMISSION_INFLIGHT_METRIC,
    ADMISSION_WAITING_METRIC,
    EXECUTION_INFLIGHT_METRIC,
    MEMORY_JOB_QUEUE_METRIC,
    OLDEST_QUEUE_AGE_METRIC,
    OPEN_RUNS_METRIC,
    QUEUE_DEPTH_METRIC,
    record_gauge,
)
from .run_service import admission_gate_stats

logger = get_logger(__name__)

QUEUE_STAGES: Final = ("WAITING_RUNTIME", "WAITING_MODEL")
ACTIVE_RUN_STATUSES: Final = ("CREATED", "RUNNING", "WAITING_TOOL", "WAITING_INPUT")
_PENDING_JOB_STATES: Final = ("PENDING", "RETRY")
_RUNNING_JOB_STATE: Final = "RUNNING"
MEMORY_JOB_STATES: Final = (_PENDING_JOB_STATES[0], _RUNNING_JOB_STATE, _PENDING_JOB_STATES[1])


@dataclass(frozen=True, slots=True)
class CapacityGauges:
    queue_depth: dict[str, int]
    oldest_queue_age_sec: dict[str, float]
    execution_inflight: int
    open_runs: int
    memory_jobs: dict[str, int]
    admission_inflight: int
    admission_waiting: int


def _memory_job_counts(tenant_id: str) -> sa.ColumnElement[dict[str, int]]:
    memory_sub = (
        select(
            MemoryConsolidationJob.status.label("state"),
            func.count().label("job_count"),
        )
        .where(
            MemoryConsolidationJob.tenant_id == tenant_id,
            MemoryConsolidationJob.is_deleted == sa.false(),
            sa.or_(
                MemoryConsolidationJob.status.in_(_PENDING_JOB_STATES),
                MemoryConsolidationJob.status == _RUNNING_JOB_STATE,
            ),
        )
        .group_by(MemoryConsolidationJob.status)
        .subquery()
    )
    return (
        select(
            func.coalesce(
                func.jsonb_object_agg(memory_sub.c.state, memory_sub.c.job_count),
                sa.text("'{}'::jsonb"),
            )
        )
        .select_from(memory_sub)
        .scalar_subquery()
    )


async def _read_gauges_row(factory: SessionFactory, tenant_id: str) -> sa.Row[Any]:
    age_expr = func.extract(
        "epoch",
        func.statement_timestamp()
        - func.coalesce(RunRecord.queued_at, RunRecord.create_time),
    )
    columns: list[sa.ColumnElement[int] | sa.ColumnElement[float] | sa.ColumnElement[dict[str, int]]] = []
    for stage in QUEUE_STAGES:
        stage_condition = RunRecord.queue_stage == stage
        columns.append(func.count().filter(stage_condition).label(f"count_{stage}"))
        columns.append(func.max(age_expr).filter(stage_condition).label(f"age_{stage}"))
    columns.append(
        func.count()
        .filter(
            sa.and_(
                RunRecord.status == "RUNNING",
                RunRecord.queue_stage.is_(None),
            )
        )
        .label("inflight")
    )
    columns.append(func.count().label("open_runs"))
    columns.append(_memory_job_counts(tenant_id).label("memory_jobs"))
    statement = (
        select(*columns)
        .select_from(RunRecord)
        .where(
            RunRecord.tenant_id == tenant_id,
            RunRecord.is_deleted == sa.false(),
            RunRecord.status.in_(ACTIVE_RUN_STATUSES),
        )
    )
    async with factory() as session:
        return (await session.execute(statement)).one()


async def read_capacity_gauges(
    factory: SessionFactory, *, tenant_id: str
) -> CapacityGauges:
    row = await _read_gauges_row(factory, tenant_id)
    queue_depth: dict[str, int] = {}
    oldest: dict[str, float] = {}
    for index, stage in enumerate(QUEUE_STAGES):
        queue_depth[stage] = int(row[index * 2] or 0)
        oldest[stage] = float(row[index * 2 + 1] or 0.0)
    offset = len(QUEUE_STAGES) * 2
    inflight = int(row[offset] or 0)
    open_runs = int(row[offset + 1] or 0)
    raw_memory = row[offset + 2] or {}
    memory = {state: 0 for state in MEMORY_JOB_STATES}
    if isinstance(raw_memory, dict):
        for state, count in raw_memory.items():
            if str(state) in memory:
                memory[str(state)] = int(count or 0)
    stats = admission_gate_stats()
    return CapacityGauges(
        queue_depth=queue_depth,
        oldest_queue_age_sec=oldest,
        execution_inflight=inflight,
        open_runs=open_runs,
        memory_jobs=memory,
        admission_inflight=stats.inflight,
        admission_waiting=stats.waiting,
    )


def publish_capacity_gauges(gauges: CapacityGauges) -> None:
    for stage in QUEUE_STAGES:
        record_gauge(
            QUEUE_DEPTH_METRIC,
            gauges.queue_depth.get(stage, 0),
            {"stage": stage},
        )
        record_gauge(
            OLDEST_QUEUE_AGE_METRIC,
            gauges.oldest_queue_age_sec.get(stage, 0.0),
            {"stage": stage},
        )
    record_gauge(EXECUTION_INFLIGHT_METRIC, gauges.execution_inflight)
    record_gauge(OPEN_RUNS_METRIC, gauges.open_runs)
    for state in MEMORY_JOB_STATES:
        record_gauge(
            MEMORY_JOB_QUEUE_METRIC,
            gauges.memory_jobs.get(state, 0),
            {"state": state},
        )
    record_gauge(ADMISSION_INFLIGHT_METRIC, gauges.admission_inflight)
    record_gauge(ADMISSION_WAITING_METRIC, gauges.admission_waiting)


@db_stage_scope("bg:capacity")
async def capacity_metrics_loop(
    factory: SessionFactory, *, tenant_id: str, interval_sec: float
) -> None:
    if interval_sec <= 0:
        raise ValueError("capacity metrics interval must be positive")
    while True:
        try:
            gauges = await read_capacity_gauges(factory, tenant_id=tenant_id)
            publish_capacity_gauges(gauges)
        except Exception as exc:  # noqa: BLE001 - 采样失败不杀死维护循环
            logger.warning(
                "capacity_metrics_sample_failed", extra={"error_type": type(exc).__name__}
            )
        await asyncio.sleep(interval_sec)
