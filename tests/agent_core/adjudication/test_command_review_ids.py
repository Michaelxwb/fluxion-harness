"""命令审核中断/提示 id 的稳定性：重入挂起不产生重复中断与重复提示。"""

from __future__ import annotations

import uuid

import pytest


def _ids():
    # human_question 依赖 Unix-only 运行时；Windows 上跳过，Linux/CI 执行。
    pytest.importorskip("resource")
    from muad_agent_runtime.application.human_question import (
        command_review_ids,
        command_review_interrupt_id,
        command_review_prompt_event_id,
    )

    return command_review_interrupt_id, command_review_prompt_event_id, command_review_ids


def test_ids_are_stable_for_same_run_and_call() -> None:
    interrupt_id, prompt_id, _ = _ids()
    run_id = uuid.uuid4()
    assert interrupt_id(run_id, "call-1") == interrupt_id(run_id, "call-1")
    assert prompt_id(run_id, "call-1") == prompt_id(run_id, "call-1")


def test_ids_differ_by_call_and_run() -> None:
    interrupt_id, _, _ = _ids()
    run_id = uuid.uuid4()
    assert interrupt_id(run_id, "call-1") != interrupt_id(run_id, "call-2")
    assert interrupt_id(run_id, "call-1") != interrupt_id(uuid.uuid4(), "call-1")


def test_interrupt_and_prompt_ids_do_not_collide() -> None:
    interrupt_id, prompt_id, _ = _ids()
    run_id = uuid.uuid4()
    # 中断主键与提示事件 id 若相同，会互相顶主键/顶去重。
    assert interrupt_id(run_id, "call-1") != prompt_id(run_id, "call-1")


def test_empty_call_id_falls_back_to_unique_ids() -> None:
    _, _, command_review_ids = _ids()
    run_id = uuid.uuid4()
    first = command_review_ids(run_id, "")
    second = command_review_ids(run_id, "")
    # 缺 tool_call_id 时两条审核不能共用退化键，否则第二条会被 session.get 跳过。
    assert first != second
    assert first[0] != first[1]
