"""Plain-language failure hints for tool/platform codes."""

from __future__ import annotations

import pytest
from muad_agent_core.failures import failure_hint
from muad_api.error_codes import ErrorCode


def test_platform_auth_is_actionable_in_both_locales() -> None:
    zh = failure_hint("PLATFORM_AUTH_REJECTED", locale="zh-CN", tool="execute")
    en = failure_hint("PLATFORM_AUTH_REJECTED", locale="en-US", tool="execute")

    assert zh.known and en.known
    assert "平台登录失败" in zh.title
    assert "凭据" in zh.next_step
    assert "Platform sign-in failed" in en.title
    assert "credential" in en.next_step


@pytest.mark.parametrize(
    "locale,action", [("zh-CN", "可访问的文件"), ("en-US", "file you can access")]
)
def test_invalid_attachment_path_has_safe_guidance(locale: str, action: str) -> None:
    restricted = "draft-tests/private/data/companies.json"
    hint = failure_hint(
        "ATTACHMENT_PATH_INVALID", locale=locale, tool="deliver_artifact", detail={"path": restricted}
    )
    assert hint.known and hint.action_owner == "USER"
    assert action in hint.next_step
    assert restricted not in hint.title + hint.next_step


@pytest.mark.parametrize(
    ("locale", "title", "scope"),
    [
        ("zh-CN", "所需附件不可用。", "当前会话"),
        ("en-US", "The required attachment is unavailable.", "this conversation"),
    ],
)
def test_missing_and_inaccessible_attachment_have_identical_guidance(
    locale: str, title: str, scope: str,
) -> None:
    missing = failure_hint("ATTACHMENT_NOT_FOUND", locale=locale, tool="execute")
    restricted = failure_hint(
        "ATTACHMENT_NOT_FOUND", locale=locale, tool="execute",
        detail={"reason": "FORBIDDEN", "owner": "another-user", "path": "/private/hidden.csv"},
    )
    assert restricted == missing
    assert missing.known and missing.action_owner == "USER"
    assert missing.title == title and scope in missing.next_step


@pytest.mark.parametrize(
    ("code", "owner", "zh_title", "zh_step", "en_title", "en_step"),
    [
        ("ATTACHMENT_TYPE_UNSUPPORTED", "USER", "附件格式", "单独上传", "attachment format", "upload"),
        ("ATTACHMENT_TOO_LARGE", "USER", "附件数量、单个文件大小或总大小", "分批",
         "number of attachments, individual file size, or total size", "batches"),
        ("ATTACHMENT_READ_UNAVAILABLE", "ADMIN", "暂时无法读取", "存储", "temporarily", "storage"),
        ("SANDBOX_UNAVAILABLE", "ADMIN", "安全执行环境", "核实", "secure execution environment", "Verify"),
    ],
)
def test_attachment_and_sandbox_hints_cover_limits_and_safe_recovery(
    code: str, owner: str, zh_title: str, zh_step: str, en_title: str, en_step: str,
) -> None:
    zh = failure_hint(code, locale="zh-CN", tool="execute")
    en = failure_hint(code, locale="en-US", tool="execute")

    assert zh.known and en.known
    assert zh.action_owner == en.action_owner == owner
    assert zh_title in zh.title and zh_step in zh.next_step
    assert en_title in en.title and en_step in en.next_step
    assert "重试" not in zh.next_step and "retry" not in en.next_step.lower()
    assert "已执行" not in zh.title and "was executed" not in en.title.lower()


def test_platform_configuration_codes_are_distinct() -> None:
    session = failure_hint("PLATFORM_SESSION_REQUIRED", locale="zh-CN")
    credential = failure_hint("CREDENTIAL_MISSING", locale="zh-CN")
    settings = failure_hint("PLATFORM_SETTINGS_UNAVAILABLE", locale="zh-CN")
    adapter = failure_hint("PLATFORM_ADAPTER_NOT_FOUND", locale="zh-CN")

    assert "登录态" in session.title
    assert "凭据未配置" in credential.title
    assert "设置" in settings.title
    assert "适配器" in adapter.title
    assert all(item.known for item in (session, credential, settings, adapter))


def test_platform_business_and_control_codes() -> None:
    business = failure_hint("PLATFORM_BUSINESS_ERROR", locale="en-US")
    control = failure_hint("CONTROL_REJECTED", locale="zh-CN")
    credential = failure_hint("CREDENTIAL_REVOKED", locale="zh-CN")

    assert "business error" in business.title
    assert "控制面" in control.title
    assert "凭据" in credential.title


def test_execution_environment_and_tool_codes() -> None:
    model = failure_hint("MODEL_UNAVAILABLE", locale="zh-CN")
    sandbox = failure_hint("SANDBOX_TIMEOUT", locale="en-US")
    workspace = failure_hint("WORKSPACE_QUOTA_EXCEEDED", locale="zh-CN")
    tool = failure_hint("TOOL_FAILED", locale="zh-CN", tool="execute")
    skill = failure_hint("SKILL_RESULT_INVALID", locale="en-US")
    mcp = failure_hint("MCP_DISCOVERY_FAILED", locale="zh-CN")

    assert "模型" in model.title
    assert "execution environment" in sandbox.title
    assert "执行环境" in workspace.title
    assert "execute" in tool.title
    assert "tool" in skill.title.lower()
    assert "工具" in mcp.title


def test_get_task_not_found_explains_user_scope_instead_of_generic_absence() -> None:
    zh = failure_hint("COMMON_NOT_FOUND", locale="zh-CN", tool="get_task")
    en = failure_hint("COMMON_NOT_FOUND", locale="en-US", tool="get_task")
    generic = failure_hint("COMMON_NOT_FOUND", locale="zh-CN", tool="execute")

    assert zh.known and en.known and generic.known
    assert "当前用户" in zh.title
    assert "其他用户" in zh.next_step
    assert "按 ID" in zh.next_step
    assert "current user" in en.title
    assert "another user" in en.next_step
    assert zh.title != generic.title


def test_run_and_task_codes_have_next_steps() -> None:
    budget = failure_hint("RUN_BUDGET_EXCEEDED", locale="zh-CN")
    deadline = failure_hint("RUN_DEADLINE_EXCEEDED", locale="en-US")
    no_progress = failure_hint("RUN_NO_PROGRESS", locale="zh-CN")
    capacity = failure_hint("RUN_CAPACITY_EXCEEDED", locale="zh-CN")
    task = failure_hint("TASK_DEADLINE_EXCEEDED", locale="en-US")

    assert "轮次" in budget.title and budget.next_step
    assert "deadline" in deadline.title and deadline.next_step
    assert "无法继续" in no_progress.title and no_progress.next_step
    assert "容量" in capacity.title and capacity.next_step
    assert "background task" in task.title.lower() and task.next_step


def test_unknown_code_gets_generic_hint_and_is_marked_unknown() -> None:
    hint = failure_hint("SOME_NEW_TOOL_ERROR", locale="zh-CN", tool="execute")

    assert hint.known is False
    assert "execute" in hint.title
    assert "SOME_NEW_TOOL_ERROR" not in hint.title
    assert hint.next_step


def test_missing_or_unknown_inputs_fall_back_without_raising() -> None:
    for code in (None, "", "   "):
        hint = failure_hint(code, locale="zh-CN")
        assert hint.known is False
        assert hint.title

    assert "平台登录失败" in failure_hint("platform_auth_rejected", locale="zh-CN").title
    # Unknown locale falls back to zh-CN instead of inventing a language.
    assert "平台登录失败" in failure_hint("PLATFORM_AUTH_REJECTED", locale="fr-FR").title
    assert failure_hint("PLATFORM_AUTH_REJECTED", locale=None) == failure_hint("PLATFORM_AUTH_REJECTED")


def test_hint_is_deterministic() -> None:
    first = failure_hint("PLATFORM_AUTH_REJECTED", locale="en-US", tool="execute")
    second = failure_hint("PLATFORM_AUTH_REJECTED", locale="en-US", tool="execute")

    assert first == second


@pytest.mark.parametrize(
    ("reason", "zh_fragment", "en_fragment"),
    [
        ("CONTRACT_MISSING", "缺少调用契约", "lacks an invocation contract"),
        ("CONTRACT_INVALID", "调用契约无效", "invocation contract is invalid"),
    ],
)
def test_skill_invocation_contract_errors_are_distinct_admin_actions(
    reason: str, zh_fragment: str, en_fragment: str
) -> None:
    detail = {"reason": reason, "repair": "REIMPORT_SKILL"}
    zh = failure_hint("SKILL_INVOCATION_INVALID", locale="zh-CN", detail=detail)
    en = failure_hint("SKILL_INVOCATION_INVALID", locale="en-US", detail=detail)

    assert zh.known and en.known
    assert zh_fragment in zh.title
    assert en_fragment in en.title
    assert "管理员重新导入" in zh.next_step
    assert "administrator can reimport" in en.next_step
    assert zh.action_owner == en.action_owner == "ADMIN"


def test_skill_invocation_contract_without_repair_does_not_invent_action() -> None:
    zh = failure_hint(
        "SKILL_INVOCATION_INVALID",
        locale="zh-CN",
        detail={"reason": "CONTRACT_MISSING"},
    )
    en = failure_hint(
        "SKILL_INVOCATION_INVALID",
        locale="en-US",
        detail={"reason": "CONTRACT_MISSING"},
    )
    assert "缺少调用契约" in zh.title
    assert "lacks an invocation contract" in en.title
    assert "重新导入" not in zh.next_step
    assert "reimport" not in en.next_step.lower()
    assert zh.action_owner == en.action_owner == "ADMIN"


def test_skill_invocation_input_failure_uses_generic_hint_without_owner() -> None:
    zh = failure_hint(
        "SKILL_INVOCATION_INVALID",
        locale="zh-CN",
        detail={"reason": "CHANNEL_MISMATCH", "field": "payload.input"},
    )
    en = failure_hint(
        "SKILL_INVOCATION_INVALID",
        locale="en-US",
        detail={"reason": "CHANNEL_MISMATCH", "field": "payload.input"},
    )
    assert zh.known and en.known
    assert "技能调用无效" in zh.title
    assert "skill invocation is invalid" in en.title.lower()
    assert zh.action_owner is None and en.action_owner is None


def test_skill_invocation_without_detail_does_not_guess_contract_cause() -> None:
    zh = failure_hint("SKILL_INVOCATION_INVALID", locale="zh-CN")
    en = failure_hint("SKILL_INVOCATION_INVALID", locale="en-US")
    assert "缺少调用契约" not in zh.title and "调用契约无效" not in zh.title
    assert "lacks an invocation contract" not in en.title.lower()
    assert "invocation contract is invalid" not in en.title.lower()
    assert zh.action_owner is None and en.action_owner is None


def test_template_and_contract_failure_codes_have_aligned_hints() -> None:
    invalid_zh = failure_hint("INVALID_ARGUMENTS", locale="zh-CN")
    invalid_en = failure_hint("INVALID_ARGUMENTS", locale="en-US")
    assert invalid_zh.known and invalid_en.known
    assert invalid_zh.action_owner == invalid_en.action_owner == "USER"
    assert "请求信息" in invalid_zh.title
    assert "request" in invalid_en.title.lower()

    violation_zh = failure_hint("SKILL_OUTPUT_CONTRACT_VIOLATION", locale="zh-CN")
    violation_en = failure_hint("SKILL_OUTPUT_CONTRACT_VIOLATION", locale="en-US")
    assert violation_zh.known and violation_en.known
    assert violation_zh.action_owner == violation_en.action_owner == "ADMIN"
    assert "约定" in violation_zh.title
    assert "report its failure" in violation_en.title.lower()
    assert "工具执行失败" not in violation_zh.title
    assert "A tool failed" not in violation_en.title

    for code in ("PLATFORM_AUTH_REJECTED", "PLATFORM_BUSINESS_ERROR", "SKILL_EXECUTION_FAILED"):
        assert failure_hint(code, locale="zh-CN").known
        assert failure_hint(code, locale="en-US").known


@pytest.mark.parametrize(
    ("reason", "zh_fragment", "en_fragment"),
    [
        ("CONTRACT_MISSING", "缺少定时执行配置", "lacks scheduling configuration"),
        ("CONTRACT_INVALID", "定时执行配置无效", "scheduling configuration is invalid"),
    ],
)
def test_schedule_contract_errors_are_distinct_admin_actions(
    reason: str, zh_fragment: str, en_fragment: str
) -> None:
    detail = {"field": "payload.skill_id", "reason": reason, "repair": "REIMPORT_SKILL"}

    zh = failure_hint(
        "SCHEDULE_INVOCATION_CONTRACT_MISSING", locale="zh-CN", detail=detail
    )
    en = failure_hint(
        "SCHEDULE_INVOCATION_CONTRACT_MISSING", locale="en-US", detail=detail
    )

    assert zh.known and en.known
    assert zh_fragment in zh.title
    assert en_fragment in en.title
    assert "REIMPORT_SKILL" not in zh.next_step
    assert "管理员重新导入" in zh.next_step
    assert "administrator can reimport" in en.next_step
    assert zh.action_owner == en.action_owner == "ADMIN"


def test_schedule_contract_without_detail_does_not_guess_or_pick_a_repair() -> None:
    zh = failure_hint("SCHEDULE_INVOCATION_CONTRACT_MISSING", locale="zh-CN")
    en = failure_hint("SCHEDULE_INVOCATION_CONTRACT_MISSING", locale="en-US")

    assert zh.known and en.known
    assert "缺少" not in zh.title and "无效" not in zh.title
    assert "missing" not in en.title.lower() and "invalid" not in en.title.lower()
    assert "REIMPORT" not in zh.next_step and "reimport" not in en.next_step.lower()
    assert zh.action_owner is None and en.action_owner is None


def test_schedule_contract_reason_without_repair_does_not_invent_the_action() -> None:
    zh = failure_hint(
        "SCHEDULE_INVOCATION_CONTRACT_MISSING",
        locale="zh-CN",
        detail={"reason": "CONTRACT_MISSING"},
    )
    en = failure_hint(
        "SCHEDULE_INVOCATION_CONTRACT_MISSING",
        locale="en-US",
        detail={"reason": "CONTRACT_MISSING"},
    )

    assert "缺少定时执行配置" in zh.title
    assert "lacks scheduling configuration" in en.title
    assert "重新导入" not in zh.next_step
    assert "reimport" not in en.next_step.lower()
    assert zh.action_owner == en.action_owner == "ADMIN"


@pytest.mark.parametrize(
    ("detail", "zh_fragment", "en_fragment"),
    [
        ({}, "原样重做", "repeated as submitted"),
        ({"gate_reason": "UNVERIFIED_WRITE"}, "尚未核对", "not been verified"),
    ],
)
def test_retry_guard_points_at_the_previous_result_not_the_input(
    detail: dict[str, object], zh_fragment: str, en_fragment: str
) -> None:
    zh = failure_hint("TOOL_RETRY_UNSAFE", locale="zh-CN", tool="execute", detail=detail)
    en = failure_hint("TOOL_RETRY_UNSAFE", locale="en-US", tool="execute", detail=detail)

    assert zh.known and en.known
    assert zh_fragment in zh.title
    assert en_fragment in en.title
    assert "修正输入" not in zh.next_step
    assert "fix the input" not in en.next_step.lower()
    assert "核对" in zh.next_step or "结果" in zh.next_step
    assert "verify" in en.next_step.lower() or "review" in en.next_step.lower()


def test_unresolved_failure_gate_has_a_distinct_action() -> None:
    zh = failure_hint(
        "TOOL_RETRY_UNSAFE", locale="zh-CN", detail={"gate_reason": "FAILURE_UNRESOLVED"}
    )
    en = failure_hint(
        "TOOL_RETRY_UNSAFE", locale="en-US", detail={"gate_reason": "FAILURE_UNRESOLVED"}
    )

    assert "尚未解决" in zh.title
    assert "unresolved" in en.title.lower()
    assert "其他执行方式" in zh.next_step
    assert "another execution path" in en.next_step
    assert zh.action_owner == en.action_owner == "NONE"


def test_schedule_field_errors_are_user_owned() -> None:
    timezone = failure_hint("SCHEDULE_TIMEZONE_REQUIRED", locale="zh-CN")
    incomplete = failure_hint("SCHEDULE_PARAMETER_INCOMPLETE", locale="en-US")

    assert timezone.action_owner == "USER"
    assert "时区" in timezone.title
    assert incomplete.action_owner == "USER"
    assert "required information" in incomplete.title


def test_command_review_codes_have_actionable_hints() -> None:
    blocked_zh = failure_hint("COMMAND_BLOCKED", locale="zh-CN")
    blocked_en = failure_hint("COMMAND_BLOCKED", locale="en-US")
    unavailable_zh = failure_hint("COMMAND_ADJUDICATOR_UNAVAILABLE", locale="zh-CN")
    unavailable_en = failure_hint("COMMAND_ADJUDICATOR_UNAVAILABLE", locale="en-US")

    assert blocked_zh.known and blocked_en.known
    assert "审核拦截" in blocked_zh.title
    assert "security review" in blocked_en.title.lower()
    assert blocked_zh.action_owner == blocked_en.action_owner == "USER"

    assert unavailable_zh.known and unavailable_en.known
    assert "暂不可用" in unavailable_zh.title
    assert "unavailable" in unavailable_en.title.lower()
    assert unavailable_zh.action_owner == unavailable_en.action_owner == "ADMIN"


TOOL_FACING_CODES = frozenset(
    {
        ErrorCode.COMMON_VALIDATION_ERROR.value,
        ErrorCode.COMMON_BAD_REQUEST.value,
        ErrorCode.COMMON_NOT_FOUND.value,
        ErrorCode.COMMON_CONFLICT.value,
        ErrorCode.COMMON_INTERNAL_ERROR.value,
        ErrorCode.PLATFORM_SETTINGS_UNAVAILABLE.value,
        ErrorCode.RUN_TOOL_FAILURE_UNRESOLVED.value,
        "PROMOTION_SOURCE_INVALID",
        "RUN_NOT_COMPLETED",
        "RUN_SKILL_CALL_MISSING",
        "TOOL_RETRY_UNSAFE",
        "TOOL_NOT_FOUND",
        "TOOL_FAILED",
        "SKILL_NOT_EFFECTIVE",
    }
) | frozenset(
    code.value
    for code in ErrorCode
    if code.value.startswith(("SCHEDULE_", "TOOL_"))
)


@pytest.mark.parametrize("locale", ["zh-CN", "en-US"])
def test_every_tool_facing_code_has_a_semantic_hint_in_both_locales(locale: str) -> None:
    missing = [
        code
        for code in sorted(TOOL_FACING_CODES)
        if not failure_hint(code, locale=locale, tool="draft_schedule").known
    ]

    assert not missing, f"codes without a hint: {missing}"


def test_schedule_past_fire_time_keeps_localized_recovery() -> None:
    zh = failure_hint("SCHEDULE_NO_FUTURE_OCCURRENCE", locale="zh-CN")
    en = failure_hint("SCHEDULE_NO_FUTURE_OCCURRENCE", locale="en-US")

    assert zh.known and en.known
    assert "未来的时间" in zh.next_step
    assert "错误码" in zh.next_step
    assert "future time" in en.next_step
    assert "error code" in en.next_step
