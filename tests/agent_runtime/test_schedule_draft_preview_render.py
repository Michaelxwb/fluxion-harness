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
        effective_name="会议提醒",
        recurrence={"kind": "CRON", "cron": "0 9 * * *", "timezone": "Asia/Shanghai"},
        destination={"kind": "NONE"},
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


def test_underscores_in_names_are_not_markdown_emphasis() -> None:
    card = _card(before=False, after=True)
    card.preview.effective_name = "华东制造集团_事件跟踪表_工作日导出_09:15"
    card.preview.diff = [
        ScheduleDiffEntry(field="name", before="旧_名称", after="新_名称")
    ]

    text = render_schedule_draft_preview(card, locale="zh-CN")

    assert r"华东制造集团\_事件跟踪表\_工作日导出\_09:15" in text
    assert r"旧\_名称 → 新\_名称" in text


def test_once_card_hides_internal_changes_in_both_locales() -> None:
    from muad_contracts.scheduling import Recurrence, ScheduleDestination

    card = _card(before=False, after=True)
    card.preview.recurrence = Recurrence(kind="ONCE", run_at=card.expires_at, timezone="Asia/Shanghai")
    card.preview.destination = ScheduleDestination(kind="BOUND_IM", channel="WECOM")
    card.preview.diff = [ScheduleDiffEntry(field="payload", before={"script": "private"}, after={})]
    zh = render_schedule_draft_preview(card, locale="zh-CN")
    en = render_schedule_draft_preview(card, locale="en-US")
    assert "仅执行一次" in zh and "你的企业微信" in zh and "执行内容已调整" in zh
    assert "once only" in en and "WeCom" in en
    assert "private" not in zh + en and "首次触发" not in zh and "budget" not in en.lower()


def test_preview_keeps_links_and_blocks_literal() -> None:
    card = _card(before=False, after=True)
    card.preview.effective_name = r"# [日报](https://example.com) ~~旧~~ A\B"
    text = render_schedule_draft_preview(card, locale="zh-CN")
    assert r"\# \[日报\](https://example.com) \~\~旧\~\~ A\\B" in text
