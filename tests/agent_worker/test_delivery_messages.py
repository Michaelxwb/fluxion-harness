"""投递正文：投递的是最终结果/问题而不是一句「已完成」（FEAT-04 / RULE-i18n-001）。"""

from __future__ import annotations

import uuid

from muad_agent_worker.delivery.messages import (
    MAX_ERROR_CHARS,
    MAX_RESULT_CHARS,
    build_delivery_message,
    build_human_question_message,
    task_title,
)
from muad_agent_worker.infrastructure.models.task import TaskExecution


def _task(**values: object) -> TaskExecution:
    defaults: dict[str, object] = {"status": "COMPLETED", "input_json": {}}
    defaults.update(values)
    return TaskExecution(**defaults)


def test_completed_message_carries_result_summary() -> None:
    text = build_delivery_message(
        _task(result_json={"summary": "A 客户策略合规"}), "zh-CN", title="A 客户周报"
    ).text
    assert text == "后台任务已完成：A 客户周报\nA 客户策略合规"


def test_completed_structured_result_is_compacted_and_truncated() -> None:
    text = build_delivery_message(
        _task(result_json={"rows": ["x" * 5000]}), "en-US", title="Weekly report"
    ).text
    assert text.startswith("Background task completed: Weekly report\n{\"rows\"")
    assert len(text.splitlines()[1]) == MAX_RESULT_CHARS


def test_batch_result_reports_counts_and_artifact_reference() -> None:
    artifact = uuid.uuid4()
    text = build_delivery_message(
        _task(
            result_json={"mode": "ALL", "total": 20, "succeeded": 18, "failed": 2, "cancelled": 0},
            result_artifact_id=artifact,
        ),
        "zh-CN",
        title="A 客户周报",
    ).text
    assert "共 20 项：成功 18，失败 2，取消 0" in text
    assert str(artifact) in text


def test_failed_and_deadline_and_cancelled_messages() -> None:
    failed = build_delivery_message(
        _task(status="FAILED", error_code="SKILL_EXECUTION_FAILED", error_message="boom"),
        "zh-CN",
        title="A 客户周报",
    ).text
    assert failed == (
        "后台任务失败：A 客户周报\n原因：技能执行失败：boom。请稍后重试或联系管理员。"
        "（错误码：SKILL_EXECUTION_FAILED）"
    )
    contract = build_delivery_message(
        _task(
            status="FAILED",
            error_code="SKILL_OUTPUT_CONTRACT_VIOLATION",
            error_message="Skill exited non-zero without a failure envelope",
        ),
        "zh-CN",
        title="A 客户周报",
    ).text
    assert "没有返回可核验的失败信息" in contract
    assert "SKILL_OUTPUT_CONTRACT_VIOLATION" in contract
    assert "Skill exited" not in contract
    assert "任务中心" not in contract
    platform_503 = build_delivery_message(
        _task(
            status="FAILED",
            error_code="SKILL_EXECUTION_FAILED",
            error_message="接口返回 HTTP 503",
        ),
        "zh-CN",
        title="A 客户周报",
    ).text
    assert "接口返回 HTTP 503" in platform_503
    assert "稍后重试" in platform_503
    english = build_delivery_message(
        _task(status="FAILED", error_code="SKILL_EXECUTION_FAILED", error_message="boom"),
        "en-US",
        title="Weekly report",
    ).text
    assert english == (
        "Background task failed: Weekly report\n"
        "Reason: The skill execution failed: boom. Retry later or contact an administrator. "
        "(code: SKILL_EXECUTION_FAILED)"
    )
    deadline = build_delivery_message(
        _task(status="FAILED", error_code="TASK_DEADLINE_EXCEEDED"), "en-US", title="Weekly report"
    ).text
    assert deadline == "Background task missed its deadline: Weekly report"
    cancelled = build_delivery_message(
        _task(status="CANCELLED"), "fr-FR", title="A 客户周报"
    ).text
    assert cancelled == "后台任务已取消：A 客户周报", "未知 locale 回落 zh-CN"


def test_failed_task_keeps_partial_result_summary() -> None:
    """审核拒绝先保存部分结果：失败投递也要带上已产出的摘要，而不是只剩错误码。"""
    text = build_delivery_message(
        _task(
            status="FAILED",
            error_code="COMMAND_BLOCKED",
            error_message="adjudication denied tool call(s): execute",
            result_json={
                "text": "已完成 30.30.12.2 的排查结论",
                "denied": ["execute:COMMAND_BLOCKED"],
                "partial": True,
            },
        ),
        "zh-CN",
        title="A 客户周报",
    ).text
    assert text == (
        "后台任务失败：A 客户周报\n"
        "原因：命令被审核拒绝，未执行。请稍后重试或联系管理员。（错误码：COMMAND_BLOCKED）\n"
        "已保留部分结果：已完成 30.30.12.2 的排查结论"
    )


def test_blocked_error_codes_use_adjudication_specific_reason() -> None:
    """F14：审核相关错误码不再落到通用失败文案。"""
    expected = {
        "COMMAND_BLOCKED": "命令被审核拒绝，未执行",
        "SANDBOX_UNAVAILABLE": "沙箱不可用，已按安全策略拒绝执行",
        "TASK_COMMAND_BLOCKED": "任务包含被拒绝的命令，未执行",
    }
    for error_code, reason in expected.items():
        text = build_delivery_message(
            _task(status="FAILED", error_code=error_code), "zh-CN", title="A 客户周报"
        ).text
        assert f"原因：{reason}。" in text, error_code
        assert "原因：执行失败。" not in text, error_code


def test_too_small_failure_explains_the_channel_limit() -> None:
    text = build_delivery_message(
        _task(status="FAILED", error_code="ARTIFACT_TOO_SMALL"),
        "zh-CN",
        title="A 客户周报",
    ).text

    assert "文件太小" in text
    assert "ARTIFACT_TOO_SMALL" in text


def test_task_title_prefers_schedule_name_then_reminder_text() -> None:
    assert task_title(_task(), "A 客户周报", "zh-CN") == "A 客户周报"
    assert (
        task_title(_task(input_json={"reminder_text": "喝水"}), None, "zh-CN") == "喝水"
    ), "立即任务的提醒正文就是它的可读名字"
    assert task_title(_task(), None, "en-US") == "Background task"


def test_human_question_message_is_a_short_task_center_pointer() -> None:
    text = build_human_question_message(title="A 客户周报", locale="zh-CN").text
    assert "A 客户周报" in text
    assert "任务中心" in text
    assert "请选择客户" not in text
    assert "message_id" not in text and "secret" not in text.lower()


def test_failure_detail_is_bounded_and_unknown_errors_stay_private() -> None:
    task = _task(status="FAILED", error_code="SKILL_EXECUTION_FAILED", error_message="x" * 9000)
    text = build_delivery_message(task, "zh-CN", title="日报").text
    assert "x" * (MAX_ERROR_CHARS - 1) + "…" in text
    assert text.endswith("（错误码：SKILL_EXECUTION_FAILED）")
    task.error_code = "UNEXPECTED"
    task.error_message = "internal details"
    text = build_delivery_message(task, "en-US", title="Report").text
    assert "internal details" not in text
    assert "The task failed" in text
