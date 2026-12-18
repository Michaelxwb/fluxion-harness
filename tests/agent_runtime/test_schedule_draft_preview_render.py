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
from muad_contracts.scheduling import (
    ScheduleDestination,
    ScheduleDiffEntry,
    SchedulePreview,
)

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
    assert "模式：提醒" in zh and "Mode: Reminder" in en
    assert "执行内容：开会" in zh and "What it does: 开会" in en
    assert "预算：不消耗模型预算" in zh and "Budget: no model budget used" in en
    assert "private" not in zh + en and "首次触发" not in zh


def test_preview_keeps_links_and_blocks_literal() -> None:
    card = _card(before=False, after=True)
    card.preview.effective_name = r"# [日报](https://example.com) ~~旧~~ A\B"
    text = render_schedule_draft_preview(card, locale="zh-CN")
    assert r"\# \[日报\](https://example.com) \~\~旧\~\~ A\\B" in text


def _card_for(
    mode: str,
    payload: object,
    what: str,
    *,
    dependencies: list[str] | None = None,
    dependency_labels: list[str] | None = None,
    budget_source: str = "NONE",
    destination: dict[str, object] | None = None,
) -> ScheduleDraftPreview:
    first_fire_at = datetime.now(UTC) + timedelta(hours=1)
    preview = SchedulePreview.model_validate(
        {
            "mode": mode,
            "payload": payload,
            "session_target": "isolated",
            "what": what,
            "effective_name": "会议提醒",
            "recurrence": {
                "kind": "CRON",
                "cron": "0 9 * * *",
                "timezone": "Asia/Shanghai",
            },
            "destination": destination or {"kind": "NONE"},
            "first_fire_at": first_fire_at.isoformat(),
            "timezone": "Asia/Shanghai",
            "delivery": "NONE",
            "budget_source": budget_source,
            "dependencies": dependencies or [],
            "dependency_labels": dependency_labels or [],
        }
    )
    return ScheduleDraftPreview(
        draft_id=uuid.uuid4(),
        draft_hash="sha256:" + "b" * 64,
        kind="CREATE",
        expires_at=first_fire_at,
        preview=preview,
    )


@pytest.mark.parametrize(
    ("mode", "payload", "what", "zh_mode", "en_mode"),
    [
        ("REMINDER", {"kind": "REMINDER", "text": "开会"}, "开会", "模式：提醒", "Mode: Reminder"),
        (
            "SKILL",
            {"kind": "SKILL_PLAN", "skill_id": str(uuid.uuid4()), "input": {}, "argv": []},
            "用周报 Skill 生成简报",
            "模式：固定 Skill",
            "Mode: Fixed Skill",
        ),
        (
            "AGENTIC",
            {"kind": "AGENT_TURN", "prompt": "汇总上周数据", "tools_allow": []},
            "汇总上周数据",
            "模式：智能体回合",
            "Mode: Agent turn",
        ),
    ],
)
def test_all_modes_render_mode_and_execution_content(
    mode: str,
    payload: dict[str, object],
    what: str,
    zh_mode: str,
    en_mode: str,
) -> None:
    card = _card_for(mode, payload, what)
    zh = render_schedule_draft_preview(card, locale="zh-CN")
    en = render_schedule_draft_preview(card, locale="en-US")

    assert zh_mode in zh
    assert en_mode in en
    assert f"执行内容：{what}" in zh
    assert f"What it does: {what}" in en
    assert "预算：不消耗模型预算" in zh
    assert "结果投递：结果保存在任务中心，不主动推送" in zh


def test_dependency_labels_show_business_names_and_fallback_to_count() -> None:
    dependency_keys = [
        f"SKILL:{uuid.uuid4()}:weekly-report",
        "MCP:crm:customer.report",
    ]
    card = _card_for(
        "AGENTIC",
        {"kind": "AGENT_TURN", "prompt": "汇总", "tools_allow": []},
        "汇总",
        dependencies=dependency_keys,
        dependency_labels=["周报", "customer.report"],
        budget_source="PLATFORM",
    )
    zh = render_schedule_draft_preview(card, locale="zh-CN")
    en = render_schedule_draft_preview(card, locale="en-US")
    assert "依赖：周报、customer.report" in zh
    assert "Depends on: 周报, customer.report" in en
    assert "预算：按平台设置" in zh and "Budget: platform settings" in en
    assert "SKILL:" not in zh + en and "MCP:" not in zh + en
    for key in dependency_keys:
        assert key not in zh + en

    card.preview.dependency_labels = []
    zh_fallback = render_schedule_draft_preview(card, locale="zh-CN")
    en_fallback = render_schedule_draft_preview(card, locale="en-US")
    assert "依赖 2 项" in zh_fallback
    assert "Depends on 2 items" in en_fallback
    assert "SKILL:" not in zh_fallback + en_fallback
    assert "MCP:" not in zh_fallback + en_fallback

    # 旧/脏标签含 UUID、内部 key 或不足名称数时绝不外露，退回数量。
    dirty_uuid = str(uuid.uuid4())
    card.preview.dependency_labels = [dirty_uuid, "MCP:crm:customer.report"]
    dirty = render_schedule_draft_preview(card, locale="zh-CN")
    assert "依赖 2 项" in dirty
    assert dirty_uuid not in dirty and "MCP:" not in dirty


def test_long_what_and_markdown_are_truncated_and_escaped() -> None:
    card = _card_for(
        "REMINDER",
        {"kind": "REMINDER", "text": "开会"},
        "# 标题 " + "*" * 2000 + " _tail_",
        dependencies=["SKILL:" + str(uuid.uuid4()) + ":k"],
        dependency_labels=[],
    )
    text = render_schedule_draft_preview(card, locale="zh-CN")
    what_line = next(line for line in text.splitlines() if line.startswith("执行内容："))
    assert "…" in what_line
    assert "*" * 20 not in what_line
    assert len(what_line) < 400
    assert "依赖 1 项" in text

    card.preview.effective_name = "# 标题 [x](https://example.com) " + "y" * 500
    escaped = render_schedule_draft_preview(card, locale="zh-CN")
    assert r"\# 标题" in escaped
    assert "[x](https://example.com)" not in escaped


def test_delivery_target_lines_cover_bound_current_and_other() -> None:
    bound = _card_for(
        "AGENTIC",
        {"kind": "AGENT_TURN", "prompt": "汇总", "tools_allow": []},
        "汇总",
        destination={"kind": "BOUND_IM", "channel": "WECOM"},
    )
    zh = render_schedule_draft_preview(bound, locale="zh-CN")
    en = render_schedule_draft_preview(bound, locale="en-US")
    assert "结果投递：推送到 你的企业微信" in zh
    assert "Delivery: Push to Your WeCom" in en

    bound.preview.destination = ScheduleDestination.model_validate(
        {"kind": "CURRENT_IM"}
    )
    assert "结果投递：推送到当前会话" in render_schedule_draft_preview(bound, locale="zh-CN")

    bound.preview.destination = ScheduleDestination.model_validate({"kind": "OTHER"})
    assert "结果推送到已配置的推送目标" in render_schedule_draft_preview(
        bound, locale="zh-CN"
    )
