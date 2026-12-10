"""review 人工确认：待确认文本提示（命令原文 + 原因 + 一次性审核说明），不含审核附加信息。

`ask_user` 改为普通文本问答后，review 待确认以一条助手文本消息呈现，
用户文本回复经 `normalize_decision` 收敛为 approve/reject。
"""

from __future__ import annotations

import pytest
from muad_agent_runtime.application.adjudication import (
    COMMAND_REVIEW_INTERRUPT,
    command_review_prompt,
    normalize_decision,
)


def test_interrupt_type_constant() -> None:
    assert COMMAND_REVIEW_INTERRUPT == "COMMAND_REVIEW"


def test_prompt_contains_command_and_reason() -> None:
    prompt = command_review_prompt("rm -rf /data", "命中破坏性操作")
    assert "rm -rf /data" in prompt
    assert "命中破坏性操作" in prompt


def test_prompt_contains_reply_guidance() -> None:
    prompt = command_review_prompt("ls", "")
    assert "批准" in prompt
    assert "拒绝" in prompt


def test_prompt_without_reason_omits_reason_line() -> None:
    prompt = command_review_prompt("ls", "")
    assert "原因：" not in prompt


def test_prompt_explains_single_review_and_real_error() -> None:
    """文案需向用户说明：本条命令只审核一次，批准后同命令直接执行不再重复询问，
    且失败会原样返回真实错误，避免"反复批准"的困惑。"""
    prompt = command_review_prompt("bash /tmp/x.sh", "命中风险")
    assert "只审核一次" in prompt
    assert "不再重复询问" in prompt
    assert "真实错误" in prompt


def test_prompt_carries_no_adjudicator_extras() -> None:
    """提示不承接 score/findings/trace 等审核工具附加信息。"""
    prompt = command_review_prompt("rm -rf /data", "命中破坏性操作")
    for leaked in ("score", "findings", "trace", "evidence"):
        assert leaked not in prompt.lower()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("approve", "approve"),
        ("批准", "approve"),
        ("同意", "approve"),
        ("APPROVE", "approve"),
        ("reject", "reject"),
        ("拒绝", "reject"),
        ("", "reject"),
        ("whatever", "reject"),
    ],
)
def test_normalize_decision(raw: str, expected: str) -> None:
    assert normalize_decision(raw) == expected
