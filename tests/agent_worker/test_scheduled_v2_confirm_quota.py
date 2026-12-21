"""FEAT-04：确认创建 Schedule 的事务内用户配额复检（真实 HTTP + PostgreSQL）。"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from httpx import AsyncClient
from muad_agent_worker.application.ports import PlatformSettingsSnapshot
from muad_agent_worker.infrastructure.models.task import (
    TaskEvent,
    TaskExecution,
    TaskSchedule,
    TaskScheduleRevision,
)
from muad_agent_worker.main import app
from muad_contracts import (
    ResolvedAgent,
    ScheduleAdmissionMaterials,
    ScheduleAdmissionRequest,
    ScheduleModelMaterials,
)

from agent_worker.conftest import TenantContext
from agent_worker.test_scheduled_v2_confirm import (
    confirm,
    count_rows,
    load_draft,
    load_schedule,
    reject,
    seed_draft,
    submissions,
)

pytestmark = pytest.mark.integration


class _Materials:
    async def resolve_schedule_materials(
        self, tenant_id: str, payload: ScheduleAdmissionRequest
    ) -> ScheduleAdmissionMaterials:
        return ScheduleAdmissionMaterials(
            mode=payload.mode,
            agent=ResolvedAgent(
                id=payload.agent_id,
                key="agent",
                revision=1,
                instructions="be brief",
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
    def __init__(self, max_schedules_per_user: int) -> None:
        self._settings = {"schedule": {"max_schedules_per_user": max_schedules_per_user}}

    async def fetch_snapshot(
        self, *, tenant_id: str, trace_id: str = ""
    ) -> PlatformSettingsSnapshot:
        return PlatformSettingsSnapshot(revision=1, settings=self._settings)


@pytest.fixture(autouse=True)
def _boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app.state, "schedule_materials_client", _Materials(), raising=False)
    monkeypatch.setattr(
        app.state,
        "platform_settings_client",
        _Settings(50),
        raising=False,
    )


def _set_quota(monkeypatch: pytest.MonkeyPatch, max_schedules_per_user: int) -> None:
    monkeypatch.setattr(
        app.state,
        "platform_settings_client",
        _Settings(max_schedules_per_user),
        raising=False,
    )


async def test_confirm_create_rechecks_schedule_quota_and_rolls_back(
    client: AsyncClient, tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_quota(monkeypatch, 2)
    owner, agent = uuid.uuid4(), uuid.uuid4()
    drafts = [
        await seed_draft(tenant, owner=owner, agent=agent)
        for _ in range(3)
    ]

    first = await confirm(
        client, tenant, drafts[0], actor=owner, key="quota-1", ref="ref-1"
    )
    second = await confirm(
        client, tenant, drafts[1], actor=owner, key="quota-2", ref="ref-2"
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert await count_rows(tenant, TaskSchedule) == 2
    assert await count_rows(tenant, TaskScheduleRevision) == 2
    assert len(await submissions(tenant)) == 2

    rejected = await confirm(
        client, tenant, drafts[2], actor=owner, key="quota-3", ref="ref-3"
    )

    assert rejected.status_code == 429, rejected.text
    assert rejected.json()["code"] == "SCHEDULE_QUOTA_EXCEEDED"
    assert rejected.json()["data"]["limit"] == "SCHEDULES"
    assert await count_rows(tenant, TaskSchedule) == 2
    assert await count_rows(tenant, TaskScheduleRevision) == 2
    assert await count_rows(tenant, TaskExecution) == 0
    assert await count_rows(tenant, TaskEvent) == 2
    assert len(await submissions(tenant)) == 2
    pending = await load_draft(tenant, drafts[2].id)
    assert pending.status == "PENDING"
    assert pending.confirmed_at is None and pending.schedule_id is None

    replay = await confirm(
        client, tenant, drafts[0], actor=owner, key="quota-1", ref="ref-1"
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == first.json()["data"]
    assert await count_rows(tenant, TaskSchedule) == 2
    assert len(await submissions(tenant)) == 2


async def test_concurrent_confirms_do_not_exceed_user_quota(
    client: AsyncClient, tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_quota(monkeypatch, 1)
    owner, agent = uuid.uuid4(), uuid.uuid4()
    first_draft = await seed_draft(tenant, owner=owner, agent=agent)
    second_draft = await seed_draft(tenant, owner=owner, agent=agent)

    first, second = await asyncio.gather(
        confirm(
            client,
            tenant,
            first_draft,
            actor=owner,
            key="concurrent-1",
            ref="concurrent-ref-1",
        ),
        confirm(
            client,
            tenant,
            second_draft,
            actor=owner,
            key="concurrent-2",
            ref="concurrent-ref-2",
        ),
    )

    statuses = sorted([first.status_code, second.status_code])
    assert statuses == [200, 429], (first.text, second.text)
    failure = first if first.status_code == 429 else second
    assert failure.json()["code"] == "SCHEDULE_QUOTA_EXCEEDED"
    assert await count_rows(tenant, TaskSchedule) == 1
    assert await count_rows(tenant, TaskScheduleRevision) == 1
    assert await count_rows(tenant, TaskEvent) == 1
    assert len(await submissions(tenant)) == 1
    statuses = {
        (await load_draft(tenant, first_draft.id)).status,
        (await load_draft(tenant, second_draft.id)).status,
    }
    assert statuses == {"CONFIRMED", "PENDING"}


async def test_update_does_not_consume_quota_and_reject_does_not_require_it(
    client: AsyncClient, tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_quota(monkeypatch, 1)
    owner, agent = uuid.uuid4(), uuid.uuid4()
    create_draft = await seed_draft(tenant, owner=owner, agent=agent)
    created = await confirm(
        client, tenant, create_draft, actor=owner, key="create-1", ref="create-ref"
    )
    assert created.status_code == 200, created.text
    schedule = await load_schedule(tenant, uuid.UUID(created.json()["data"]["schedule_id"]))
    assert schedule is not None

    update_draft = await seed_draft(
        tenant,
        owner=owner,
        agent=agent,
        kind="UPDATE",
        schedule=schedule,
        base_config_version=schedule.config_version,
        body={
            "instruction": "每天 9 点提醒我开会",
            "recurrence": {
                "kind": "CRON",
                "cron": "0 9 * * *",
                "timezone": "Asia/Shanghai",
            },
            "payload": {"kind": "REMINDER", "text": "开会"},
        },
    )
    updated = await confirm(
        client, tenant, update_draft, actor=owner, key="update-1", ref="update-ref"
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["revision_no"] == 2
    assert updated.json()["data"]["config_version"] == 2
    assert await count_rows(tenant, TaskSchedule) == 1

    extra_draft = await seed_draft(tenant, owner=owner, agent=agent)
    rejected = await reject(
        client,
        tenant,
        extra_draft,
        actor=owner,
        agent=agent,
        key="reject-1",
        ref="reject-ref",
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["data"]["status"] == "REJECTED"
    assert await count_rows(tenant, TaskSchedule) == 1
    assert (await load_draft(tenant, extra_draft.id)).status == "REJECTED"
