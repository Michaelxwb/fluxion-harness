"""TASK-015 · 最近 Fire 的 LATERAL 单行查询与长历史有界计划（S-10 / S-11）。

真实边界：真实 PostgreSQL（既有唯一索引反向扫描、ANALYZE + BUFFERS）、真实 Worker
ASGI HTTP 列表/详情；不用 mock 查询或手工构造返回。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from muad_agent_worker.application.schedule_read import ScheduleReadService
from muad_agent_worker.infrastructure.models.task import TaskSchedule
from sqlalchemy import inspect

from agent_worker.conftest import TenantContext
from agent_worker.test_scheduled_v2_read_api import (
    NOW,
    headers,
    seed_artifact,
    seed_delivery,
    seed_execution,
    seed_fire,
    seed_schedule,
)

pytestmark = pytest.mark.integration


def _last_fire_projection(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    return {
        "scheduled_at": value["scheduled_at"],
        "status": value["status"],
        "execution_status": value["execution_status"],
        "missed_count": value["missed_count"],
        "dst_resolution": value["dst_resolution"],
        "execution_id": value["execution_id"],
        "duration_ms": value["duration_ms"],
        "artifact_count": value["artifact_count"],
    }


async def test_list_and_detail_last_fire_match_latest_and_ignore_foreign_or_deleted(
    tenant: TenantContext, client: AsyncClient
) -> None:
    schedule_a, revision_a = await seed_schedule(tenant)
    schedule_b, _revision_b = await seed_schedule(tenant)
    schedule_c, revision_c = await seed_schedule(tenant)
    execution_id = await seed_execution(
        tenant,
        schedule_a,
        revision_a,
        status="COMPLETED",
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=2),
    )
    await seed_fire(
        tenant,
        schedule_a,
        revision_a,
        at=NOW - timedelta(hours=2),
        status="SKIPPED",
        skip_reason="MISFIRE",
        missed_count=4,
    )
    latest_id = await seed_fire(
        tenant,
        schedule_a,
        revision_a,
        at=NOW,
        status="EXECUTION_CREATED",
        skip_reason=None,
        missed_count=0,
        execution_id=execution_id,
    )
    await seed_delivery(
        tenant, execution_id, target_key="WECOM:first", delivered_at=NOW + timedelta(seconds=7)
    )
    await seed_artifact(tenant, execution_id, logical_file_id=uuid.uuid4(), version=1)
    # 同 Schedule 的外租户与软删除 Fire 不应被选为最近 Fire。
    other_tenant = f"{tenant.tenant_id}-other"
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO task.schedule_fire "
                "(id, tenant_id, schedule_id, schedule_revision_id, scheduled_at, status,"
                " missed_count, is_deleted, create_time, update_time) VALUES "
                "(gen_random_uuid(), :other_tenant, :schedule_id, :revision_id, :at,"
                " 'SKIPPED', 9, false, now(), now())"
            ),
            {
                "other_tenant": other_tenant,
                "schedule_id": schedule_a,
                "revision_id": revision_a,
                "at": NOW + timedelta(hours=5),
            },
        )
        await session.execute(
            sa.text(
                "INSERT INTO task.schedule_fire "
                "(id, tenant_id, schedule_id, schedule_revision_id, scheduled_at, status,"
                " missed_count, is_deleted, create_time, update_time) VALUES "
                "(gen_random_uuid(), :tenant, :schedule_id, :revision_id, :at,"
                " 'SKIPPED', 8, true, now(), now())"
            ),
            {
                "tenant": tenant.tenant_id,
                "schedule_id": schedule_a,
                "revision_id": revision_a,
                "at": NOW + timedelta(hours=6),
            },
        )
    await seed_fire(
        tenant,
        schedule_c,
        revision_c,
        at=NOW - timedelta(minutes=5),
        status="SKIPPED",
        skip_reason="OVERLAP",
        missed_count=1,
    )

    listing = await client.get(
        "/internal/schedules",
        params={"page": 1, "page_size": 20},
        headers=headers(tenant),
    )
    assert listing.status_code == 200, listing.text
    items = {item["schedule_id"]: item for item in listing.json()["data"]["items"]}
    assert items[str(schedule_a)]["last_fire"] == {
        "scheduled_at": NOW.isoformat().replace("+00:00", "Z"),
        "status": "EXECUTION_CREATED",
        "execution_status": "COMPLETED",
        "missed_count": 0,
        "dst_resolution": None,
        "execution_id": str(execution_id),
        "duration_ms": 7_000,
        "artifact_count": 1,
    }
    assert items[str(schedule_b)]["last_fire"] is None
    assert items[str(schedule_c)]["last_fire"] == {
        "scheduled_at": (NOW - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        "status": "SKIPPED",
        "execution_status": None,
        "missed_count": 1,
        "dst_resolution": None,
        "execution_id": None,
        "duration_ms": None,
        "artifact_count": 0,
    }
    assert _last_fire_projection(items[str(schedule_a)]["last_fire"])["status"] == "EXECUTION_CREATED"
    assert latest_id is not None

    detail_a = await client.get(
        f"/internal/schedules/{schedule_a}", headers=headers(tenant)
    )
    detail_b = await client.get(
        f"/internal/schedules/{schedule_b}", headers=headers(tenant)
    )
    assert detail_a.status_code == 200 and detail_b.status_code == 200
    assert detail_a.json()["data"]["last_fire"] == items[str(schedule_a)]["last_fire"]
    assert detail_b.json()["data"]["last_fire"] is None

    # 直接逐条按唯一索引取最新 Fire，与批量 LATERAL 结果一致。
    async with tenant.session_factory() as session:
        direct = await ScheduleReadService(session)._last_fires(  # noqa: SLF001
            [schedule_a, schedule_b, schedule_c], tenant_id=tenant.tenant_id
        )
    assert set(direct) == {schedule_a, schedule_c}
    assert direct[schedule_a].execution_id == execution_id
    assert direct[schedule_c].status == "SKIPPED"
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.text("DELETE FROM task.schedule_fire WHERE tenant_id = :tenant"),
            {"tenant": other_tenant},
        )


async def _seed_history_fires(
    tenant: TenantContext,
    schedule_id: uuid.UUID,
    revision_id: uuid.UUID,
    *,
    count: int,
    latest: datetime,
    base_offset_sec: int = 0,
) -> None:
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                """
                INSERT INTO task.schedule_fire
                (id, tenant_id, schedule_id, schedule_revision_id, scheduled_at, status,
                 skip_reason, missed_count, is_deleted, create_time, update_time)
                SELECT gen_random_uuid(), :tenant, :schedule, :revision,
                       CAST(:latest AS timestamptz) - (n * interval '1 second'),
                       'SKIPPED', 'MISFIRE', 0, false,
                       CAST(:latest AS timestamptz) - (n * interval '1 second'),
                       CAST(:latest AS timestamptz) - (n * interval '1 second')
                FROM generate_series(CAST(:start_n AS int), CAST(:end_n AS int)) AS n
                """
            ),
            {
                "tenant": tenant.tenant_id,
                "schedule": schedule_id,
                "revision": revision_id,
                "latest": latest,
                "start_n": 1 + base_offset_sec,
                "end_n": base_offset_sec + count,
            },
        )


async def _explain_last_fires(
    tenant: TenantContext, schedule_ids: list[uuid.UUID]
) -> str:
    ids = ", ".join(f"'{item}'" for item in schedule_ids)
    sql = f"""
        EXPLAIN (ANALYZE, BUFFERS)
        SELECT s.id, lf.scheduled_at, lf.status, e.status
        FROM task.task_schedule s
        LEFT JOIN LATERAL (
            SELECT f.scheduled_at, f.status, f.execution_id
            FROM task.schedule_fire f
            WHERE f.tenant_id = :tenant
              AND f.schedule_id = s.id
              AND f.is_deleted = false
            ORDER BY f.scheduled_at DESC, f.id DESC
            LIMIT 1
        ) lf ON true
        LEFT JOIN task.task_execution e
          ON e.id = lf.execution_id
         AND e.tenant_id = s.tenant_id
        WHERE s.id IN ({ids})
          AND s.tenant_id = :tenant
          AND s.is_deleted = false
    """
    async with tenant.session_factory() as session:
        await session.execute(sa.text("ANALYZE task.schedule_fire"))
        rows = await session.execute(sa.text(sql), {"tenant": tenant.tenant_id})
        return "\n".join(str(row[0]) for row in rows.all())


async def _capture_last_fire_sql(
    tenant: TenantContext, schedule_ids: list[uuid.UUID]
) -> str:
    statements: list[str] = []

    def capture(_conn, _cursor, statement, _params, _context, _executemany) -> None:
        if "latest_fire" in statement:
            statements.append(statement)

    from muad_agent_worker.infrastructure.db import get_engine

    engine = get_engine()
    sa.event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with tenant.session_factory() as session:
            await ScheduleReadService(session)._last_fires(  # noqa: SLF001
                schedule_ids, tenant_id=tenant.tenant_id
            )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert len(statements) == 1
    return statements[0]


def _assert_bounded_plan(plan: str) -> None:
    assert "Seq Scan on task_schedule_fire" not in plan
    assert "Seq Scan on schedule_fire" not in plan
    index_match = re.search(r"Index Scan using (\w+) on schedule_fire f", plan)
    assert index_match is not None, plan
    assert index_match.group(1) in {
        "uq_schedule_fire_occurrence",
        "ix_schedule_fire_schedule_scheduled",
    }, plan


async def test_last_fire_query_is_lateral_bounded_across_history_growth(
    tenant: TenantContext,
) -> None:
    schedule_id, revision_id = await seed_schedule(tenant)
    await _seed_history_fires(
        tenant, schedule_id, revision_id, count=500, latest=NOW
    )
    small_plan = await _explain_last_fires(tenant, [schedule_id])
    _assert_bounded_plan(small_plan)
    small_hits = int(re.search(r"Buffers: shared hit=(\d+)", small_plan).group(1))  # type: ignore[union-attr]

    await _seed_history_fires(
        tenant,
        schedule_id,
        revision_id,
        count=5000,
        latest=NOW,
        base_offset_sec=1000,
    )
    large_plan = await _explain_last_fires(tenant, [schedule_id])
    _assert_bounded_plan(large_plan)
    large_hits = int(re.search(r"Buffers: shared hit=(\d+)", large_plan).group(1))  # type: ignore[union-attr]
    assert large_hits <= small_hits + 20, (
        f"历史增长 100 倍后 Buffer 读取不应线性放大：{small_hits} -> {large_hits}"
    )

    statement = await _capture_last_fire_sql(tenant, [schedule_id])
    upper = statement.upper()
    assert "LATERAL" in upper
    assert "LIMIT" in upper
    assert "ORDER BY" in upper and "SCHEDULED_AT DESC" in upper
    assert "ID DESC" not in upper, "唯一 occurrence 已保证 scheduled_at 唯一，无需 id 打破索引顺序"
    assert "IS_DELETED" in upper

    async with tenant.session_factory() as session:
        connection = await session.connection()
        indexes = await connection.run_sync(
            lambda sync: {
                item["name"] for item in inspect(sync).get_indexes("schedule_fire", schema="task")
            }
        )
    assert "uq_schedule_fire_occurrence" in indexes
    assert not any("latest" in str(name) or "recent" in str(name) for name in indexes), (
        "最近 Fire 不新增索引，避免写放大"
    )


async def test_list_projection_and_missing_revision_pagination(tenant: TenantContext) -> None:
    ids = sorted([(await seed_schedule(tenant, status="PAUSED"))[0] for _ in range(3)])
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskSchedule)
            .where(TaskSchedule.tenant_id == tenant.tenant_id)
            .values(update_time=NOW)
        )
        await session.execute(
            sa.update(TaskSchedule)
            .where(TaskSchedule.id == ids[0])
            .values(current_revision_id=None, update_time=NOW)
        )
    sql: list[str] = []

    def capture(_conn, _cursor, statement: str, *_args) -> None:
        sql.append(statement)

    async with tenant.session_factory() as session:
        service = ScheduleReadService(session)
        conn = (await session.connection()).sync_connection
        sa.event.listen(conn, "before_cursor_execute", capture)
        assert await service.list_page(tenant_id=tenant.tenant_id, agent_ids=()) == ([], 0)
        assert not sql
        for page in (1, 2):
            rows, total = await service.list_page(tenant_id=tenant.tenant_id, page=page, page_size=2)
            assert total == 3 and [item.schedule_id for item in rows] == [ids[page]]
            assert rows[0].last_fire is None and not rows[0].pending_human
            assert len(sql) == 4
            projection = sql[1].split("FROM", 1)[0]
            assert len(projection.split(",")) == 10
            assert "payload_json" not in projection and "context_json" not in projection
            sql.clear()
        assert await service.list_page(tenant_id=tenant.tenant_id, page=3, page_size=2) == ([], 3)
        assert len(sql) == 2
