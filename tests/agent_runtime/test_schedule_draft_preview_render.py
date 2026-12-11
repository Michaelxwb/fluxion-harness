"""Draft 卡片差异不能被 120 字符截断吞掉。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from muad_agent_runtime.application.schedule_draft_events import (
    ScheduleDraftPreview,
    render_schedule_draft_preview,
)
from muad_contracts import ReminderPayload
from muad_contracts.scheduling import ScheduleDiffEntry, SchedulePreview

pytestmark = pytest.mark.integration


def _card(*, before: bool, after: bool) -> ScheduleDraftPreview:
    first_fire_at = datetime.now(UTC) + timedelta(hours=1)
    preview = SchedulePreview(
        mode="REMINDER",
        payload=ReminderPayload(text="开会"),
        session_target="isolated",
        what="开会",
        when="CRON 0 9 * * * (Asia/Shanghai)",
        first_fire_at=first_fire_at,
        timezone="Asia/Shanghai",
        delivery="NONE",
        diff=[
            ScheduleDiffEntry(
                field="policy.workday_only", before=before, after=after
            )
        ],
    )
    return ScheduleDraftPreview(
        draft_id=uuid.uuid4(),
        draft_hash="sha256:" + "a" * 64,
        kind="UPDATE",
        expires_at=first_fire_at,
        preview=preview,
    )


def test_workday_only_change_is_visible_in_preview_card() -> None:
    enabled = render_schedule_draft_preview(_card(before=False, after=True), locale="zh-CN")
    disabled = render_schedule_draft_preview(_card(before=True, after=False), locale="zh-CN")

    assert "仅工作日：否 → 是" in enabled
    assert "仅工作日：是 → 否" in disabled
    assert enabled != disabled
