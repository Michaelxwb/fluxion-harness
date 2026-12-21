"""TASK-014 · Draft 过期有效状态、确认过期与有界保留清理（S-09 / S-11）。

真实边界：真实 PostgreSQL（单查询派生、FOR UPDATE SKIP LOCKED、FK 摘除、游标/批事务）、
真实 FastAPI 路由与受信身份头。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from httpx import AsyncClient
from muad_agent_worker.application.ports import PlatformSettingsSnapshot
from muad_agent_worker.application.schedule_drafts import load_draft, owned_draft
from muad_agent_worker.application.schedule_retention import (
    RetentionCursor,
    ScheduleRetentionLoop,
    ScheduleRetentionService,
)
from muad_agent_worker.infrastructure.db import get_engine, get_session_factory
from muad_agent_worker.infrastructure.models.task import (
    TaskSchedule,
    TaskScheduleDraft,
)
from muad_agent_worker.infrastructure.models.task_submission import TaskSubmission
from muad_agent_worker.main import app
from muad_agent_worker.metrics import install_worker_metrics
from muad_api import render_metrics
from muad_contracts import ScheduleDraftRequest

from agent_worker.conftest import TenantContext
from agent_worker.helpers import internal_service_headers
from agent_worker.test_scheduled_v2_confirm import (
    confirm,
    reminder_body,
    seed_draft,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 15, 9, 0, tzinfo=UTC)
TZ = "Asia/Shanghai"
HASH = "sha256:" + "a" * 64


@pytest.fixture(autouse=True)
def _preflight_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    from muad_contracts import (
        ResolvedAgent,
        ScheduleAdmissionMaterials,
        ScheduleAdmissionRequest,
        ScheduleModelMaterials,
    )

    class _Materials:
        async def resolve_schedule_materials(
            self, tenant_id: str, payload: ScheduleAdmissionRequest
        ) -> ScheduleAdmissionMaterials:
            return ScheduleAdmissionMaterials(
                mode=payload.mode,
                agent=ResolvedAgent(
                    id=payload.agent_id, key="agent", revision=1, instructions="be brief"
                ),
                model=ScheduleModelMaterials(
                    id=uuid.uuid4(),
                    revision=1,
                    model_id="gpt-4o-mini",
                    protocol="OPENAI",
                ),
                settings_revision=1,
            )

    class _Settings:
        revision = 1

        async def fetch_snapshot(
            self, *, tenant_id: str, trace_id: str = ""
        ) -> PlatformSettingsSnapshot:
            return PlatformSettingsSnapshot(revision=1, settings={})

    monkeypatch.setattr(app.state, "schedule_materials_client", _Materials(), raising=False)
    monkeypatch.setattr(app.state, "platform_settings_client", _Settings(), raising=False)


def _read_headers(tenant: TenantContext, owner: uuid.UUID, agent: uuid.UUID) -> dict[str, str]:
    return internal_service_headers(
        tenant.tenant_id,
        **{"X-Actor-User-Id": str(owner), "X-Agent-Id": str(agent)},
    )


async def _seed_raw_draft(
    tenant: TenantContext,
    *,
    status: str,
    expires_delta: timedelta,
    update_delta: timedelta | None = None,
    create_delta: timedelta | None = None,
    owner: uuid.UUID | None = None,
    agent: uuid.UUID | None = None,
) -> TaskScheduleDraft:
    owner = owner or uuid.uuid4()
    agent = agent or uuid.uuid4()
    created = NOW + (create_delta if create_delta is not None else timedelta(0))
    updated = NOW + (update_delta if update_delta is not None else (create_delta or timedelta(0)))
    payload = ScheduleDraftRequest.model_validate(reminder_body()).model_dump(mode="json")
    draft = TaskScheduleDraft(
        id=uuid.uuid4(),
        tenant_id=tenant.tenant_id,
        owner_user_id=owner,
        agent_id=agent,
        kind="CREATE",
        draft_hash=HASH,
        payload_json=payload,
        preview_json={"mode": "REMINDER"},
        status=status,
        expires_at=NOW + expires_delta,
        idempotency_key=f"raw-draft-{uuid.uuid4()}",
        create_time=created,
        update_time=updated,
    )
    async with tenant.session_factory() as session, session.begin():
        session.add(draft)
    return draft


async def _attach_submission(
    tenant: TenantContext, draft: TaskScheduleDraft
) -> tuple[uuid.UUID, dict[str, Any]]:
    response = {"draft_id": str(draft.id), "status": "PENDING", "marker": "preserved"}
    submission = TaskSubmission(
        id=uuid.uuid4(),
        tenant_id=tenant.tenant_id,
        idempotency_key=f"sub-{uuid.uuid4()}",
        endpoint="schedule-drafts",
        request_fingerprint="sha256:" + "f" * 64,
        actor_user_id=draft.owner_user_id,
        response_json=response,
        schedule_draft_id=draft.id,
    )
    async with tenant.session_factory() as session, session.begin():
        session.add(submission)
    return submission.id, response


async def _draft_row(tenant: TenantContext, draft_id: uuid.UUID) -> TaskScheduleDraft | None:
    async with tenant.session_factory() as session:
        return await session.get(TaskScheduleDraft, draft_id)


async def _count_schedule(tenant: TenantContext) -> int:
    async with tenant.session_factory() as session:
        return int(
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(TaskSchedule)
                .where(TaskSchedule.tenant_id == tenant.tenant_id)
            )
            or 0
        )


async def _get_draft(
    client: AsyncClient,
    tenant: TenantContext,
    draft_id: uuid.UUID,
    *,
    owner: uuid.UUID,
    agent: uuid.UUID,
):
    return await client.get(
        f"/internal/schedule-drafts/{draft_id}",
        headers=_read_headers(tenant, owner, agent),
    )


async def test_read_derives_expired_in_one_sql_without_database_now_roundtrip(
    client: AsyncClient, tenant: TenantContext
) -> None:
    owner, agent = uuid.uuid4(), uuid.uuid4()
    draft = await seed_draft(tenant, owner=owner, agent=agent, expires_in=-5)

    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    engine = get_engine()
    sa.event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        response = await _get_draft(client, tenant, draft.id, owner=owner, agent=agent)
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture)

    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "EXPIRED"
    assert len(statements) == 1, f"读面必须单 SQL 派生状态：{statements}"
    assert "CASE WHEN" in statements[0].upper()
    assert "statement_timestamp" not in statements[0].lower()
    raw = await _draft_row(tenant, draft.id)
    assert raw is not None and raw.status == "PENDING", "读面派生不修改持久状态"

    # 持久状态仍 PENDING 但已过期：确认仍按过期拒绝，且不产生任何业务行。
    denied = await confirm(client, tenant, draft, actor=owner)
    assert denied.status_code == 409
    assert denied.json()["code"] == "SCHEDULE_DRAFT_EXPIRED"
    assert await _count_schedule(tenant) == 0
    # 非过期 PENDING 读面仍是 PENDING。
    fresh = await seed_draft(tenant, owner=owner, agent=agent, expires_in=600)
    fresh_response = await _get_draft(client, tenant, fresh.id, owner=owner, agent=agent)
    assert fresh_response.status_code == 200
    assert fresh_response.json()["data"]["status"] == "PENDING"


async def test_load_draft_directly_marks_only_expired_pending(
    tenant: TenantContext,
) -> None:
    owner, agent = uuid.uuid4(), uuid.uuid4()
    expired = await seed_draft(tenant, owner=owner, agent=agent, expires_in=-1)
    confirmed = await seed_draft(
        tenant, owner=owner, agent=agent, expires_in=-1, status="CONFIRMED"
    )
    async with tenant.session_factory() as session:
        first = await load_draft(
            session,
            expired.id,
            identity=await _identity(tenant, owner, agent),
        )
        second = await load_draft(
            session,
            confirmed.id,
            identity=await _identity(tenant, owner, agent),
        )
    assert first["status"] == "EXPIRED"
    assert second["status"] == "CONFIRMED", "只有 PENDING 过期才派生 EXPIRED"

    # owned_draft 同时携带派生有效状态，不额外查时钟。
    async with tenant.session_factory() as session:
        loaded = await owned_draft(
            session,
            expired.id,
            tenant_id=tenant.tenant_id,
            owner_user_id=owner,
        )
    from muad_agent_worker.application.schedule_drafts import draft_response

    assert draft_response(loaded)["status"] == "EXPIRED"


async def _identity(tenant: TenantContext, owner: uuid.UUID, agent: uuid.UUID):
    from muad_agent_worker.application.schedule_drafts import DraftIdentity

    return DraftIdentity(
        tenant_id=tenant.tenant_id, owner_user_id=owner, agent_id=agent
    )


async def test_expired_draft_confirm_replay_with_same_key_wins_over_expiry(
    client: AsyncClient, tenant: TenantContext
) -> None:
    owner, agent = uuid.uuid4(), uuid.uuid4()
    draft = await seed_draft(tenant, owner=owner, agent=agent, expires_in=600)
    first = await confirm(client, tenant, draft, actor=owner, key="expiry-replay", ref="ref-1")
    assert first.status_code == 200, first.text
    async with tenant.session_factory() as session, session.begin():
        await session.execute(
            sa.update(TaskScheduleDraft)
            .where(TaskScheduleDraft.id == draft.id)
            .values(expires_at=datetime.now(UTC) - timedelta(days=1))
        )
    replay = await confirm(
        client, tenant, draft, actor=owner, key="expiry-replay", ref="ref-1"
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == first.json()["data"]
    assert await _count_schedule(tenant) == 1


async def test_retention_expires_recent_pending_and_cleans_only_aged_terminal_drafts(
    tenant: TenantContext,
) -> None:
    pending_due = await _seed_raw_draft(
        tenant,
        status="PENDING",
        expires_delta=timedelta(hours=-1),
        create_delta=timedelta(days=-2),
    )
    pending_live = await _seed_raw_draft(
        tenant, status="PENDING", expires_delta=timedelta(hours=1)
    )
    confirmed_old = await _seed_raw_draft(
        tenant,
        status="CONFIRMED",
        expires_delta=timedelta(days=-40),
        create_delta=timedelta(days=-50),
    )
    expired_old = await _seed_raw_draft(
        tenant,
        status="EXPIRED",
        expires_delta=timedelta(days=-40),
        create_delta=timedelta(days=-50),
    )
    cancelled_old = await _seed_raw_draft(
        tenant,
        status="CANCELLED",
        expires_delta=timedelta(days=-40),
        create_delta=timedelta(days=-50),
    )
    rejected_old = await _seed_raw_draft(
        tenant,
        status="REJECTED",
        expires_delta=timedelta(days=5),
        create_delta=timedelta(days=-50),
        update_delta=timedelta(days=-40),
    )
    expired_recent = await _seed_raw_draft(
        tenant,
        status="EXPIRED",
        expires_delta=timedelta(days=-2),
        create_delta=timedelta(days=-3),
    )
    # 正好落在保留边界上不删除（严格 <）。
    expired_boundary = await _seed_raw_draft(
        tenant,
        status="EXPIRED",
        expires_delta=timedelta(days=-30),
        create_delta=timedelta(days=-30),
        update_delta=timedelta(days=-30),
    )
    submission_id, original_response = await _attach_submission(tenant, expired_old)
    cancelled_submission, _ = await _attach_submission(tenant, cancelled_old)

    async with tenant.session_factory() as session, session.begin():
        report = await ScheduleRetentionService(session).run_batch(
            tenant_id=tenant.tenant_id,
            fire_history_days=30,
            execution_history_days=30,
            draft_history_days=30,
            now=NOW,
        )

    assert report.drafts_expired == 1, "只把过期 PENDING 转为 EXPIRED"
    assert report.drafts_deleted == 3
    assert report.draft_submissions_detached == 2
    assert report.inspected_drafts == 3

    assert (await _draft_row(tenant, pending_due.id)).status == "EXPIRED"
    assert (await _draft_row(tenant, pending_live.id)).status == "PENDING"
    assert (await _draft_row(tenant, confirmed_old.id)).status == "CONFIRMED"
    assert (await _draft_row(tenant, expired_recent.id)).status == "EXPIRED"
    assert (await _draft_row(tenant, expired_boundary.id)).status == "EXPIRED"
    for deleted in (expired_old, cancelled_old, rejected_old):
        assert await _draft_row(tenant, deleted.id) is None

    async with tenant.session_factory() as session:
        kept = await session.get(TaskSubmission, submission_id)
        kept2 = await session.get(TaskSubmission, cancelled_submission)
    assert kept is not None and kept.schedule_draft_id is None
    assert kept.response_json == original_response
    assert kept2 is not None and kept2.schedule_draft_id is None


async def test_retention_draft_cursor_is_bounded_and_idempotent(
    tenant: TenantContext,
) -> None:
    created = [
        await _seed_raw_draft(
            tenant,
            status="EXPIRED",
            expires_delta=timedelta(days=-40 - index),
            create_delta=timedelta(days=-50 - index),
        )
        for index in range(3)
    ]
    cursor: RetentionCursor | None = RetentionCursor()
    deleted: list[uuid.UUID] = []
    while cursor is not None:
        async with tenant.session_factory() as session, session.begin():
            report = await ScheduleRetentionService(session, batch_size=1).run_batch(
                tenant_id=tenant.tenant_id,
                fire_history_days=30,
                execution_history_days=30,
                draft_history_days=30,
                cursor=cursor,
                now=NOW,
            )
        assert report.drafts_deleted <= 1
        assert report.inspected_drafts <= 1
        for item in created:
            if await _draft_row(tenant, item.id) is None:
                if item.id not in deleted:
                    deleted.append(item.id)
        cursor = report.cursor
    assert len(deleted) == 3, "有界批 + 前进游标逐条清完且不重复"
    # 幂等重跑：无候选时直接 None。
    async with tenant.session_factory() as session, session.begin():
        again = await ScheduleRetentionService(session, batch_size=1).run_batch(
            tenant_id=tenant.tenant_id,
            fire_history_days=30,
            execution_history_days=30,
            draft_history_days=30,
            cursor=RetentionCursor(),
            now=NOW,
        )
    assert again.drafts_deleted == 0 and again.drafts_expired == 0
    assert again.cursor is None


async def test_retention_draft_cleanup_concurrent_workers_are_idempotent(
    tenant: TenantContext,
) -> None:
    drafts = [
        await _seed_raw_draft(
            tenant,
            status="EXPIRED",
            expires_delta=timedelta(days=-40),
            create_delta=timedelta(days=-50 - index),
        )
        for index in range(4)
    ]
    ids = [item.id for item in drafts]
    submissions = [await _attach_submission(tenant, item) for item in drafts]

    async def run_once() -> Any:
        async with tenant.session_factory() as session, session.begin():
            return await ScheduleRetentionService(session, batch_size=4).run_batch(
                tenant_id=tenant.tenant_id,
                fire_history_days=30,
                execution_history_days=30,
                draft_history_days=30,
                now=NOW,
            )

    first, second = await asyncio.gather(run_once(), run_once())
    assert first.drafts_deleted + second.drafts_deleted == 4
    assert first.draft_submissions_detached + second.draft_submissions_detached == 4
    for draft_id in ids:
        assert await _draft_row(tenant, draft_id) is None
    async with tenant.session_factory() as session:
        for submission_id, _ in submissions:
            row = await session.get(TaskSubmission, submission_id)
            assert row is not None and row.schedule_draft_id is None


class _StubSettingsClient:
    def __init__(self, schedule: dict[str, int]) -> None:
        self._snapshot = PlatformSettingsSnapshot(
            revision=2, settings={"schedule": schedule}
        )

    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        return self._snapshot


async def test_retention_loop_uses_platform_draft_history_days_and_records_metrics(
    tenant: TenantContext,
) -> None:
    install_worker_metrics(FastAPI())
    expired = await _seed_raw_draft(
        tenant,
        status="PENDING",
        expires_delta=timedelta(hours=-1),
        create_delta=timedelta(hours=-2),
    )
    aged = await _seed_raw_draft(
        tenant,
        status="EXPIRED",
        expires_delta=timedelta(days=-7),
        create_delta=timedelta(days=-10),
    )
    recent = await _seed_raw_draft(
        tenant,
        status="EXPIRED",
        expires_delta=timedelta(hours=-2),
        create_delta=timedelta(days=-2),
    )
    before = render_metrics()
    loop = ScheduleRetentionLoop(
        get_session_factory(),
        _StubSettingsClient(
            {
                "max_execution_history_days": 30,
                "max_fire_history_days": 7,
                "max_draft_history_days": 5,
            }
        ),
        tenant_id=tenant.tenant_id,
        interval_sec=30,
    )
    tick = await loop.run_once(now=NOW)
    after = render_metrics()

    assert tick.drafts_expired == 1
    assert tick.drafts_deleted == 1, "7 天前终态按设置 5 天保留期清理，2 天前保留"
    assert (await _draft_row(tenant, expired.id)).status == "EXPIRED"
    assert await _draft_row(tenant, aged.id) is None
    assert await _draft_row(tenant, recent.id) is not None
    assert 'schedule_retention_total{kind="drafts_expired"} 1' in after
    assert "schedule_retention_total" in before
    assert 'schedule_retention_total{kind="drafts_deleted"} 1' in after
