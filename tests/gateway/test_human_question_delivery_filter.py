"""IM HUMAN_QUESTION delivery is a short pointer, never the full background question."""

from __future__ import annotations

from muad_agent_worker.delivery.messages import build_human_question_message

QUESTION = "请确认是否删除客户 A 的全部历史订单"


def test_im_human_question_has_no_question_body() -> None:
    message = build_human_question_message(title="日报任务", locale="zh-CN")

    assert "日报任务" in message.text
    assert "任务中心" in message.text
    assert QUESTION not in message.text
    assert "需要你确认" in message.text


def test_im_human_question_english_copy_is_short() -> None:
    message = build_human_question_message(title="Daily report", locale="en-US")

    assert "Daily report" in message.text
    assert "task center" in message.text.lower()
    assert QUESTION not in message.text
