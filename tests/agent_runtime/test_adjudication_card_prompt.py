"""TASK：无命令文本的 review 卡片兜底——题干不能是空串，用户要能看到确认对象。"""

from muad_agent_runtime.application.adjudication.card import command_review_prompt


def test_command_review_prompt_shows_placeholder_when_text_missing() -> None:
    prompt = command_review_prompt("", "命令意图不可判（无可审文本）")

    assert "命令执行需人工确认" in prompt
    assert "没有可展示的命令文本" in prompt
    assert "命令意图不可判" in prompt


def test_command_review_prompt_keeps_command_text_when_present() -> None:
    prompt = command_review_prompt("  ls -la /tmp  ", "高危命令")

    assert "ls -la /tmp" in prompt
    assert "没有可展示的命令文本" not in prompt
