"""`ExecutionOutcome` classification matrix (design §4.2 / §8 unit)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from muad_agent_core.tools import (
    BusinessStatus,
    FailureLayer,
    ToolError,
    shell_outcome,
    skill_execution_outcome,
    skill_result_outcome,
)


def _skill_payload(
    status: str,
    *,
    stdout: str = "",
    stderr: str = "",
    result: Any = None,
    exit_code: int | None = 0,
    output_truncated: bool = False,
) -> dict[str, Any]:
    """The structured executor envelope consumed by the Worker task path."""
    return {
        "status": status,
        "stdout": stdout,
        "stderr": stderr,
        "result": result,
        "duration_ms": 1,
        "exit_code": exit_code,
        "outputs": [],
        "output_notice": None,
        "output_truncated": output_truncated,
    }


def test_skill_success_with_structured_result_is_confirmed() -> None:
    outcome = skill_execution_outcome(_skill_payload("SUCCEEDED", result={"answer": 42}))
    assert outcome is not None
    assert outcome.business_status is BusinessStatus.SUCCEEDED
    assert outcome.failure_layer is FailureLayer.NONE
    assert outcome.is_failure is False
    assert outcome.evidence.preview == "", "成功调用不落正文预览"


def test_skill_success_without_structured_result_is_unknown() -> None:
    outcome = skill_execution_outcome(_skill_payload("SUCCEEDED", stdout="plain text"))
    assert outcome is not None
    assert outcome.business_status is BusinessStatus.UNKNOWN
    assert outcome.is_failure is False


def test_skill_success_with_error_result_is_unknown_not_invented_failure() -> None:
    outcome = skill_execution_outcome(
        _skill_payload("SUCCEEDED", result={"ok": False, "error": "bad data"})
    )
    assert outcome is not None
    assert outcome.business_status is BusinessStatus.UNKNOWN
    assert outcome.is_failure is False


def test_skill_failure_envelope_carries_code_and_retryable() -> None:
    envelope = json.dumps(
        {
            "ok": False,
            "error": {
                "code": "UPSTREAM_5XX",
                "message": "upstream returned 502",
                "retryable": True,
            },
        }
    )
    outcome = skill_execution_outcome(
        _skill_payload("FAILED", stderr=f"log line\n{envelope}", exit_code=3)
    )
    assert outcome is not None
    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.failure_layer is FailureLayer.CONTENT
    assert outcome.error_code == "UPSTREAM_5XX"
    assert outcome.error_message == "upstream returned 502"
    assert outcome.exit_code == 3
    assert outcome.retryable is True
    assert outcome.is_failure is True


def test_skill_failure_without_envelope_is_deterministic() -> None:
    outcome = skill_execution_outcome(_skill_payload("FAILED", stderr="boom", exit_code=1))
    assert outcome is not None
    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.failure_layer is FailureLayer.CONTENT
    assert outcome.error_code == "SKILL_OUTPUT_CONTRACT_VIOLATION"
    assert outcome.error_message == (
        "Skill exited non-zero without a failure envelope "
        "(code/message/retryable) as the last stderr line; "
        "the result cannot be verified."
    )
    assert outcome.retryable is False
    assert outcome.control.outcome_known is False
    assert outcome.control.evidence_status.value == "UNKNOWN"
    assert outcome.control.retry_disposition.value == "BLOCK"


@pytest.mark.parametrize(
    ("stderr", "marker"),
    [
        ("执行失败: 客户查询接口返回 HTTP 401\n", "HTTP 401"),
        ("执行失败: 数据库连接超时\n", "数据库连接超时"),
        ("Traceback (most recent call last):\nKeyError: 'id'\n", "KeyError"),
        (json.dumps({"level": "error", "detail": "boom"}) + "\n", "boom"),
        ("", ""),
    ],
)
def test_any_non_envelope_stderr_is_a_contract_violation(stderr: str, marker: str) -> None:
    """契约判定与接口、语言、退出码无关：只看 stderr 最后有没有失败信封。"""
    outcome = skill_execution_outcome(_skill_payload("FAILED", stderr=stderr, exit_code=1))
    assert outcome is not None
    assert outcome.error_code == "SKILL_OUTPUT_CONTRACT_VIOLATION"
    assert outcome.control.outcome_known is False
    assert marker in outcome.evidence.preview


def test_skill_timeout_is_unknown_boundary_failure_not_safe_to_repeat() -> None:
    outcome = skill_execution_outcome(_skill_payload("TIMED_OUT", stderr="too slow"))
    assert outcome is not None
    assert outcome.business_status is BusinessStatus.TIMED_OUT
    assert outcome.failure_layer is FailureLayer.CONTENT
    assert outcome.retryable is False
    assert outcome.control.boundary_kind.value == "TIME"
    assert outcome.control.outcome_known is False
    assert outcome.control.evidence_status.value == "PARTIAL"
    assert outcome.control.retry_disposition.value == "BLOCK"
    assert outcome.is_failure is True


def test_skill_output_truncation_is_partial_boundary_evidence() -> None:
    outcome = skill_execution_outcome(
        _skill_payload("SUCCEEDED", stdout='{"answer": 42}', result={"answer": 42}, output_truncated=True)
    )
    assert outcome is not None
    assert outcome.business_status is BusinessStatus.SUCCEEDED
    assert outcome.control.boundary_kind.value == "OUTPUT"
    assert outcome.control.evidence_status.value == "PARTIAL"
    assert outcome.control.outcome_known is False


def test_skill_cancelled_is_not_a_failure() -> None:
    outcome = skill_execution_outcome(_skill_payload("CANCELLED", stderr="stopped"))
    assert outcome is not None
    assert outcome.business_status is BusinessStatus.CANCELLED
    assert outcome.failure_layer is FailureLayer.NONE
    assert outcome.is_failure is False


def test_workspace_and_draft_payloads_are_not_business_executions() -> None:
    workspace = {"stdout": "", "stderr": "grep: no match", "exit_code": 1, "changed_files": []}
    draft = {"stdout": "", "stderr": "boom", "exit_code": 1, "revision": 2}
    assert skill_execution_outcome(workspace) is None
    assert skill_execution_outcome(draft) is None


def test_shell_outcome_keeps_exit_code_and_evidence_without_business_failure() -> None:
    outcome = shell_outcome(
        stdout="",
        stderr="grep: no match",
        exit_code=1,
        output_truncated=True,
    )
    assert outcome.business_status is BusinessStatus.NOT_APPLICABLE
    assert outcome.failure_layer is FailureLayer.NONE
    assert outcome.exit_code == 1
    assert "grep: no match" in outcome.evidence.preview
    assert outcome.evidence.output_truncated is True
    assert outcome.is_failure is False


def test_shell_outcome_evidence_strips_nul_bytes() -> None:
    """证据预览必须清掉 NUL，否则写 `runtime.tool_call_audit` 时 Postgres 拒绝 `\\x00`。

    `/proc/*/cmdline`、`/proc/*/environ`、`/dev/shm/*`、二进制文件输出天然含 `\\x00`；原样落库
    会抛 `CharacterNotInRepertoireError: invalid byte sequence ... 0x00` 并让整个 Run 失败。
    见 docs/bugs/2026-11-27-run-common-internal-error-nul-audit.md。
    """
    outcome = shell_outcome(
        stdout="\x00python\x00-u\x00app.py\x00",
        stderr="",
        exit_code=0,
    )
    assert "\x00" not in outcome.evidence.preview, "NUL 字节进了证据预览，写库会失败"
    assert "app.py" in outcome.evidence.preview, "非 NUL 内容不得被改动"


def test_typed_error_outcome_keeps_declared_retryable_and_redacts_evidence() -> None:
    error = ToolError(
        "PLATFORM_AUTH_REJECTED",
        "token=super-secret-value",
        retryable=True,
        platform_sessions={
            "platforms": [
                {"key": "smoke_platform", "available": True},
                {
                    "key": "mssw_bad",
                    "available": False,
                    "error": {
                        "code": "PLATFORM_AUTH_REJECTED",
                        "detail": {"http_status": 401, "message": "signature invalid"},
                    },
                },
            ]
        },
    )
    outcome = error.outcome()
    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.failure_layer is FailureLayer.TOOL
    assert outcome.retryable is True
    assert "super-secret-value" not in outcome.evidence.preview
    assert (
        "platform_sessions: smoke_platform=ok; "
        "mssw_bad=PLATFORM_AUTH_REJECTED(http=401) signature invalid"
    ) in outcome.evidence.preview


def test_skill_result_outcome_accepts_typed_facts_without_json_parsing() -> None:
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"answer": 42},
        exit_code=0,
    )
    assert outcome.business_status is BusinessStatus.SUCCEEDED
    assert outcome.is_failure is False


@pytest.mark.parametrize("empty_error", [None, "", {}, []])
def test_empty_error_key_in_success_envelope_is_not_a_failure(empty_error: Any) -> None:
    """MSS 等平台的成功信封自带 `"error": null`（含 ""/{}/[]）：键存在但值为空不算失败。"""
    outcome = skill_result_outcome(
        status="ok",
        result={
            "ok": True,
            "status": "ok",
            "cmd_id": "cmd-1",
            "exit_code": 0,
            "stdout": "Linux host 5.4.0",
            "stderr": "",
            "truncated": False,
            "error": empty_error,
        },
        exit_code=0,
    )
    assert outcome.business_status is BusinessStatus.SUCCEEDED
    assert outcome.is_failure is False
    assert outcome.failure_layer is FailureLayer.NONE
    assert outcome.control.outcome_known is True
    assert outcome.control.retry_disposition.value == "ALLOW"
    assert outcome.control.evidence_status.value == "CONFIRMED"


def test_error_payload_in_envelope_stays_unknown() -> None:
    """`error` 携带有内容时仍按未知处理（不放宽真实失败）。"""
    outcome = skill_result_outcome(
        status="ok",
        result={"ok": True, "error": {"code": "UPSTREAM_5XX"}},
        exit_code=0,
    )
    assert outcome.business_status is BusinessStatus.UNKNOWN
    assert outcome.control.outcome_known is False


def test_stderr_success_envelope_with_null_error_is_confirmed() -> None:
    """纯文本技能：stderr 携带 `{"ok": true, "error": null}` 信封应视为可信完成。"""
    from muad_agent_core.skill.contracts import SkillExecutionResult, SkillExecutionStatus
    from muad_agent_core.skill.outputs import OutputRegistrationReport, skill_tool_outcome

    result = SkillExecutionResult(
        status=SkillExecutionStatus.SUCCEEDED,
        stdout="plain text output",
        stderr='{"ok": true, "status": "ok", "error": null}',
        exit_code=0,
        process_completed=True,
        execution_started=True,
    )
    report = OutputRegistrationReport(
        required_count=0,
        all_required_registered=True,
        artifact_refs=(),
        failures=(),
    )
    outcome = skill_tool_outcome(result, report)
    # 没有结构化 result 时业务状态仍只作证据，但“完成事实”必须可确认。
    assert outcome.business_status is BusinessStatus.UNKNOWN
    assert outcome.control.outcome_known is True
    assert outcome.control.evidence_status.value == "CONFIRMED"


def test_structured_envelope_ok_is_the_business_verdict_not_exit_code() -> None:
    """`exit_code` 只作证据：结构化信封的 `ok` 才是业务结论（沿用既有约定）。"""
    outcome = skill_result_outcome(
        status="ok",
        result={"ok": True, "error": None},
        exit_code=1,
    )
    assert outcome.business_status is BusinessStatus.SUCCEEDED
    assert outcome.exit_code == 1
    assert outcome.control.outcome_known is True


def test_confirmed_start_failure_allows_model_retry() -> None:
    """父进程/bwrap 前置启动失败没有进入执行阶段：交给模型决定是否重试。"""
    outcome = skill_result_outcome(
        status="FAILED",
        stderr="bwrap: Can't fork for pid 1: Resource temporarily unavailable",
        exit_code=1,
        execution_started=False,
    )

    assert outcome.error_code == "SKILL_EXECUTION_FAILED"
    assert outcome.retryable is True
    assert outcome.control.retry_disposition.value == "ALLOW"
    assert outcome.control.agent_disposition.value == "CONTINUE"
    assert outcome.control.outcome_known is True


def test_failure_envelope_must_be_the_last_json_object() -> None:
    envelope = json.dumps(
        {"ok": False, "error": {"code": "UPSTREAM_5XX", "message": "upstream 502", "retryable": True}}
    )
    outcome = skill_execution_outcome(
        _skill_payload(
            "FAILED",
            stderr=f"{envelope}\n{json.dumps({'status': 'completed'})}",
            exit_code=3,
        )
    )
    assert outcome is not None
    assert outcome.error_code == "SKILL_OUTPUT_CONTRACT_VIOLATION"
    assert outcome.retryable is False


def test_failed_truncated_output_is_partial_boundary_not_contract_violation() -> None:
    outcome = skill_execution_outcome(
        _skill_payload(
            "FAILED",
            stderr="Traceback: output was cut before failure envelope",
            exit_code=2,
            output_truncated=True,
        )
    )
    assert outcome is not None
    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.error_code == "SKILL_EXECUTION_FAILED"
    assert outcome.control.boundary_kind.value == "OUTPUT"
    assert outcome.control.outcome_known is False
    assert outcome.control.evidence_status.value == "PARTIAL"
    assert outcome.control.retry_disposition.value == "BLOCK"


def test_timeout_without_envelope_is_time_boundary_not_contract_violation() -> None:
    outcome = skill_result_outcome(status="TIMED_OUT", stderr="sleeping too long")
    assert outcome.business_status is BusinessStatus.TIMED_OUT
    assert outcome.error_code == "SKILL_EXECUTION_FAILED"
    assert outcome.control.boundary_kind.value == "TIME"
    assert outcome.control.outcome_known is False
    assert outcome.control.retry_disposition.value == "BLOCK"


def test_skill_execution_outcome_reads_output_notice_and_profile_cause_from_envelope() -> None:
    payload = _skill_payload("FAILED", stderr="", exit_code=0, output_truncated=True)
    payload.update(
        {
            "output_notice": "SKILL_STDOUT_LIMIT",
            "error_code": "SKILL_RESULT_INVALID",
            "profile_failure_cause": "TRUNCATION",
        }
    )

    outcome = skill_execution_outcome(payload)

    assert outcome is not None
    assert outcome.error_code == "SKILL_STDOUT_LIMIT"
    assert outcome.failure_layer is FailureLayer.CONTENT
    assert outcome.evidence.diagnostic == {
        "output_truncated": True,
        "output_notice": "SKILL_STDOUT_LIMIT",
        "profile_failure_cause": "TRUNCATION",
        "result_error_code": "SKILL_RESULT_INVALID",
    }


def test_explicit_contract_failure_keeps_contract_code_with_notice_diagnostic() -> None:
    payload = _skill_payload("FAILED", stderr="", exit_code=0, output_truncated=True)
    payload.update(
        {
            "output_notice": "SKILL_STDOUT_LIMIT",
            "error_code": "SKILL_RESULT_INVALID",
            "profile_failure_cause": "CONTRACT",
        }
    )

    outcome = skill_execution_outcome(payload)

    assert outcome is not None
    assert outcome.error_code == "SKILL_RESULT_INVALID"
    assert outcome.failure_layer is FailureLayer.TOOL
    assert outcome.evidence.diagnostic["output_notice"] == "SKILL_STDOUT_LIMIT"
    assert outcome.evidence.diagnostic["profile_failure_cause"] == "CONTRACT"


def test_structured_failure_with_observed_exit_code_is_confirmed_failure() -> None:
    """平台报告失败且信封带命令退出码：已核实失败，不是“结果未知”。

    MSS 的 `ok: false` 只表示命令退出码非零（如 `systemctl status` 对未运行服务
    返回 3）；信封同时给出 exit_code 证明进程已结束，不能再记未验证写把整个技能锁死。
    """
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={
            "ok": False,
            "status": "error",
            "cmd_id": "cmd-99ebbe200098c924",
            "exit_code": 3,
            "stdout": "● firewalld.service - firewalld - dynamic firewall daemon",
            "stderr": "exit status 3",
            "truncated": False,
            "error": "exit code 3",
        },
        exit_code=0,
    )

    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.failure_layer is FailureLayer.CONTENT
    assert outcome.error_code == "SKILL_EXECUTION_FAILED"
    assert outcome.error_message == "exit code 3"
    assert outcome.is_failure is True
    assert outcome.exit_code == 0, "外层技能进程退出码只作证据"
    assert outcome.control.outcome_known is True
    assert outcome.control.retry_disposition.value == "BLOCK"
    assert outcome.control.evidence_status.value == "CONFIRMED"


def test_structured_failure_without_observed_exit_code_stays_unknown() -> None:
    """报错信封没有命令退出码：无法区分“没执行”和“结果不可见”，仍按未知处理。"""
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"ok": False, "error": "connection reset"},
        exit_code=0,
    )

    assert outcome.business_status is BusinessStatus.UNKNOWN
    assert outcome.is_failure is False
    assert outcome.control.outcome_known is False
    assert outcome.control.evidence_status.value == "UNKNOWN"


def test_structured_failure_with_collector_truncated_output_is_partial_evidence() -> None:
    """外层采集截断：证据降级 PARTIAL，但退出码已观测，仍是已核实失败。"""
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"ok": False, "exit_code": 3, "error": "exit code 3"},
        exit_code=0,
        output_truncated=True,
    )

    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.control.outcome_known is True
    assert outcome.control.evidence_status.value == "PARTIAL"
    assert outcome.control.boundary_kind.value == "OUTPUT"


def test_structured_failure_with_envelope_truncated_flag_is_partial_evidence() -> None:
    """信封自报 truncated=true：即使外层未裁断，证据也必须是 PARTIAL。"""
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"ok": False, "exit_code": 3, "truncated": True, "error": "exit code 3"},
        exit_code=0,
    )

    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.control.outcome_known is True
    assert outcome.control.evidence_status.value == "PARTIAL"
    assert outcome.control.boundary_kind.value == "OUTPUT"


@pytest.mark.parametrize("exit_code_value", [True, False])
def test_boolean_exit_code_is_not_completion_evidence(exit_code_value: bool) -> None:
    """布尔值不是命令退出码：报错信封没有完成事实，保持 UNKNOWN。"""
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"ok": False, "exit_code": exit_code_value, "error": "exit code 1"},
        exit_code=0,
    )

    assert outcome.business_status is BusinessStatus.UNKNOWN
    assert outcome.control.outcome_known is False


def test_error_without_ok_key_and_with_exit_code_is_confirmed_failure() -> None:
    """信封没有 ok 键但给出 error 与 exit_code：同样算已核实失败。"""
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"error": "policy denied", "exit_code": 1},
        exit_code=0,
    )

    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.error_message == "policy denied"
    assert outcome.control.outcome_known is True


def test_structured_object_error_uses_exit_code_fallback_message() -> None:
    """error 不是字符串时 error_message 用退出码兜底，不能让失败没有可读原因。"""
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"error": {"code": "UPSTREAM_5XX"}, "exit_code": 3},
        exit_code=0,
    )

    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.error_message == "Platform reported failure with exit code 3."


@pytest.mark.parametrize(
    "status",
    ["rejected", "Rejected", "config_error", "platform_error", "http_401", "http_403", " REJECTED "],
)
def test_unexecuted_platform_status_is_confirmed_failure(status: str) -> None:
    """平台明确“未下发/未执行”的 status 也是可核实终态：判已核实失败，不锁技能。

    回归 2026-12-31 trace d2c9ee04：MSS 拒绝多命令拼接返回
    `{ok: false, status: "rejected", error: "拒绝执行：..."}` 且没有 exit_code，
    旧判定按“结果未知”记未验证写，把 mss-host-exec 后续调用全部拦截。
    """
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={
            "ok": False,
            "status": status,
            "command": 'sh -c "uname -a; cat /etc/os-release"',
            "error": "拒绝执行：命令包含多命令/命令替换符号 ';'。",
        },
        exit_code=0,
    )

    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.error_code == "SKILL_NOT_EXECUTED", "未执行与已执行失败用不同稳定码"
    assert outcome.error_message == "拒绝执行：命令包含多命令/命令替换符号 ';'。"
    assert outcome.control.outcome_known is True
    assert outcome.control.retry_disposition.value == "BLOCK"
    assert outcome.evidence.diagnostic["skill_status"] == status.strip().lower()


@pytest.mark.parametrize("status", ["timeout", "malformed_response", "error", ""])
def test_unobservable_platform_status_stays_unknown(status: str) -> None:
    """超时/坏响应/`error`（无退出码）/无 status：远端可能已执行，保持结果未知。"""
    result: dict[str, object] = {"ok": False, "error": "remote result unknown"}
    if status:
        result["status"] = status
    outcome = skill_result_outcome(status="SUCCEEDED", result=result, exit_code=0)

    assert outcome.business_status is BusinessStatus.UNKNOWN
    assert outcome.control.outcome_known is False


@pytest.mark.parametrize("status", ["reject", "rejected_x", "配置错误", "not_executed"])
def test_unknown_platform_status_does_not_widen_the_fact_set(status: str) -> None:
    """归一化只做 strip+lower：近似但不在白名单内的 status 不得被当成终态事实。"""
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"ok": False, "status": status, "error": "unknown failure"},
        exit_code=0,
    )

    assert outcome.business_status is BusinessStatus.UNKNOWN
    assert outcome.control.outcome_known is False


def test_executed_false_envelope_is_confirmed_unexecuted_failure() -> None:
    """信封自报 executed=false：即使 status 是未知词，也属于可核实“未下发”，不锁。"""
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"ok": False, "status": "blocked", "executed": False, "error": "policy denied"},
        exit_code=0,
    )

    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.error_code == "SKILL_NOT_EXECUTED"
    assert outcome.control.outcome_known is True


def test_executed_true_without_exit_code_stays_unknown() -> None:
    """executed=true 但没有退出码：已下发、结果未知，保持 UNKNOWN（继续上锁）。"""
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"ok": False, "status": "timeout", "executed": True, "error": "no result"},
        exit_code=0,
    )

    assert outcome.business_status is BusinessStatus.UNKNOWN
    assert outcome.control.outcome_known is False


def test_non_boolean_executed_is_not_completion_evidence() -> None:
    """executed 必须是布尔 false；字符串 "false" 不得被当成未下发事实。"""
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"ok": False, "status": "blocked", "executed": "false", "error": "policy denied"},
        exit_code=0,
    )

    assert outcome.business_status is BusinessStatus.UNKNOWN



def test_executed_false_with_timeout_status_is_contradictory_and_stays_unknown() -> None:
    """executed=false 与 timeout/malformed_response 矛盾：保守按结果未知（不采信“未下发”）。"""
    for status in ("timeout", "malformed_response"):
        outcome = skill_result_outcome(
            status="SUCCEEDED",
            result={"ok": False, "status": status, "executed": False, "error": "no result"},
            exit_code=0,
        )

        assert outcome.business_status is BusinessStatus.UNKNOWN
        assert outcome.control.outcome_known is False


def test_executed_false_is_ignored_on_process_failure_path() -> None:
    """executed 只在结构化结果路径消费：进程级 FAILED/TIMED_OUT 分支不采信 executed=false。"""
    for status in ("FAILED", "TIMED_OUT"):
        outcome = skill_result_outcome(status=status, result={"executed": False})

        assert outcome.control.outcome_known is False
