"""Shared Skill output registration/remediation eligibility (design FEAT-17).

Pure decision only: Runtime and Worker both consume this exact function so a
directory/path limit or unverified contract can never be bypassed by a host
specific condition (such as status == SUCCEEDED).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Final, Literal

from ..tools.outcome import (
    EvidenceStatus,
    ExecutionOutcome,
    FailureArtifactRef,
    is_empty_error,
    skill_result_outcome,
)
from .contracts import (
    SANDBOX_OUTPUT_LIMIT,
    SKILL_OUTPUT_PATH_INVALID,
    SKILL_STDOUT_LIMIT,
    SkillExecutionResult,
    SkillExecutionStatus,
    SkillResultContractState,
)
from .executor import parse_result

OutputAssessmentReason = Literal[
    "OK",
    "OUTPUT_PATH_INVALID",
    "OUTPUT_DIRECTORY_LIMIT",
    "CONTRACT_FAILED",
    "CONTRACT_UNVERIFIED_DUE_TO_TRUNCATION",
    "STDOUT_LIMIT_COMPLETE",
    "STDOUT_LIMIT_INCOMPLETE",
    "NOT_SUCCEEDED",
]

ASSESSMENT_REASONS: Final = frozenset(
    {
        "OK",
        "OUTPUT_PATH_INVALID",
        "OUTPUT_DIRECTORY_LIMIT",
        "CONTRACT_FAILED",
        "CONTRACT_UNVERIFIED_DUE_TO_TRUNCATION",
        "STDOUT_LIMIT_COMPLETE",
        "STDOUT_LIMIT_INCOMPLETE",
        "NOT_SUCCEEDED",
    }
)


@dataclass(frozen=True, slots=True)
class SkillOutputAssessment:
    registerable: bool
    remedy_eligible: bool
    reason: OutputAssessmentReason

    def as_payload(self) -> dict[str, object]:
        return {
            "registerable": self.registerable,
            "remedy_eligible": self.remedy_eligible,
            "reason": self.reason,
        }

    def __getitem__(self, key: str) -> object:
        if key in {"registerable", "remedy_eligible", "reason"}:
            return getattr(self, key)
        raise KeyError(key)


@dataclass(frozen=True, slots=True)
class OutputRegistrationRecord:
    """Host-neutral per-required-output registration outcome."""

    relative_path: str
    checksum: str
    artifact_id: str | None = None
    version: str | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class OutputRegistrationReport:
    required_count: int
    all_required_registered: bool
    artifact_refs: tuple[FailureArtifactRef, ...]
    failures: tuple[dict[str, str], ...]

    def payload(self) -> dict[str, object]:
        return {
            "required_count": self.required_count,
            "all_required_registered": self.all_required_registered,
            "artifact_refs": [item.as_payload() for item in self.artifact_refs],
            "registration_failures": [dict(item) for item in self.failures],
        }


def assess_skill_outputs(result: SkillExecutionResult) -> SkillOutputAssessment:
    """Closed priority: path/dir limits > contract state > stream-limit completeness > normal."""
    notice = result.output_notice
    if notice == SKILL_OUTPUT_PATH_INVALID:
        return SkillOutputAssessment(False, False, "OUTPUT_PATH_INVALID")
    if notice == SANDBOX_OUTPUT_LIMIT:
        return SkillOutputAssessment(False, False, "OUTPUT_DIRECTORY_LIMIT")
    if result.contract_state is SkillResultContractState.FAILED:
        return SkillOutputAssessment(False, False, "CONTRACT_FAILED")
    if result.contract_state is SkillResultContractState.UNVERIFIED_DUE_TO_TRUNCATION:
        return SkillOutputAssessment(
            False, False, "CONTRACT_UNVERIFIED_DUE_TO_TRUNCATION"
        )
    if notice == SKILL_STDOUT_LIMIT:
        if result.output_complete and result.contract_state in {
            None,
            SkillResultContractState.PASSED,
        }:
            return SkillOutputAssessment(True, True, "STDOUT_LIMIT_COMPLETE")
        return SkillOutputAssessment(False, False, "STDOUT_LIMIT_INCOMPLETE")
    if notice is not None:
        return SkillOutputAssessment(False, False, "NOT_SUCCEEDED")
    if (
        result.status is SkillExecutionStatus.SUCCEEDED
        and not result.output_truncated
        and not result.terminated_by_host
        and result.contract_state in {None, SkillResultContractState.PASSED}
    ):
        return SkillOutputAssessment(True, True, "OK")
    if (
        result.platform_window_limited
        and not result.output_truncated
        and not result.terminated_by_host
        and result.contract_state in {None, SkillResultContractState.PASSED}
    ):
        return SkillOutputAssessment(True, True, "OK")
    return SkillOutputAssessment(False, False, "NOT_SUCCEEDED")


def output_registration_report(
    result: SkillExecutionResult,
    records: tuple[OutputRegistrationRecord, ...],
    *,
    tool_call_id: str = "",
) -> OutputRegistrationReport:
    """Summarize complete remediation facts from the current collection/registration.

    Never shrinks the required set on a failed registration: any failure keeps
    ``all_required_registered`` false and produces no complete artifact refs.
    """
    assessment = assess_skill_outputs(result)
    required_count = len(result.outputs)
    by_path = {record.relative_path: record for record in records}
    ordered: list[OutputRegistrationRecord] = []
    failures: list[dict[str, str]] = []
    for output in result.outputs:
        record = by_path.get(output.relative_path)
        if record is None:
            failures.append(
                {
                    "relative_path": output.relative_path,
                    "error_code": assessment.reason,
                }
            )
            continue
        ordered.append(record)
        if not (record.artifact_id and record.version and record.error_code is None):
            failures.append(
                {
                    "relative_path": output.relative_path,
                    "error_code": record.error_code or assessment.reason,
                }
            )
    all_registered = (
        required_count > 0
        and len(records) == required_count
        and len(ordered) == required_count
        and not failures
    )
    refs: tuple[FailureArtifactRef, ...] = ()
    if assessment.remedy_eligible and all_registered:
        refs = tuple(
            FailureArtifactRef(
                artifact_id=str(record.artifact_id),
                version=str(record.version),
                checksum=record.checksum,
                tool_call_id=tool_call_id,
            )
            for record in ordered
        )
    return OutputRegistrationReport(
        required_count=required_count,
        all_required_registered=all_registered,
        artifact_refs=refs,
        failures=tuple(failures),
    )


def _completed_text_output(result: SkillExecutionResult, report: OutputRegistrationReport) -> bool:
    """仅宿主和登记事实能确认调用结束，纯文本不能证明外部业务成功。"""
    if result.status is not SkillExecutionStatus.SUCCEEDED or result.execution_started is not True:
        return False
    if not result.output_complete or result.exit_code != 0 or result.output_truncated:
        return False
    if result.platform_window_limited or result.platform_sessions or result.output_notice is not None:
        return False
    if result.result is not None or result.contract_state is not None or not result.stdout.strip():
        return False
    if result.execution_status is not None or result.business_conclusion is not None:
        return False
    if result.result_error_code is not None or result.profile_failure_cause is not None:
        return False
    if report.required_count and not report.all_required_registered:
        return False
    if tuple(ref.checksum for ref in report.artifact_refs) != tuple(file.checksum for file in result.outputs):
        return False
    # 无法解析的对象不能按普通文本放行，旧包的错误信封也可能缺少必填字段。
    if any(line.lstrip().startswith("{") for line in result.stdout.splitlines()):
        return False
    if not any(line.lstrip().startswith("{") for line in result.stderr.splitlines()):
        return True
    try:
        envelope = parse_result(result.stderr)
    except RecursionError:
        # JSON 嵌套超出解码上限时，仍须保留未知写保护。
        return False
    return (
        envelope is not None
        and envelope.get("ok") is not False
        and is_empty_error(envelope.get("error"))
    )


def skill_tool_outcome(result: SkillExecutionResult, report: OutputRegistrationReport) -> ExecutionOutcome:
    """Runtime 和 Worker 只从宿主执行结果与本次登记记录提取完成事实。"""
    outcome = skill_result_outcome(
        status=str(result.status),
        stdout=result.stdout,
        stderr=result.stderr,
        result=result.result,
        exit_code=result.exit_code,
        output_truncated=result.output_truncated,
        execution_status=result.execution_status,
        business_conclusion=result.business_conclusion,
        result_error_code=result.result_error_code,
        execution_started=result.execution_started,
        output_notice=result.output_notice,
        profile_failure_cause=(
            result.profile_failure_cause.value
            if result.profile_failure_cause is not None
            else None
        ),
    )
    if _completed_text_output(result, report):
        control = replace(outcome.control, outcome_known=True, evidence_status=EvidenceStatus.CONFIRMED)
        outcome = replace(outcome, control=control)
    return apply_output_report(outcome, report)


def apply_output_report(
    outcome: ExecutionOutcome, report: OutputRegistrationReport
) -> ExecutionOutcome:
    """Attach neutral registration facts/diagnostics to one tool outcome."""
    diagnostic: dict[str, object] = dict(outcome.evidence.diagnostic or {})
    if report.failures:
        diagnostic["registration_failures"] = [dict(item) for item in report.failures]
    if report.required_count:
        diagnostic["required_count"] = report.required_count
        diagnostic["all_required_registered"] = report.all_required_registered
    return replace(
        outcome,
        artifact_refs=report.artifact_refs,
        required_count=report.required_count,
        all_required_registered=report.all_required_registered,
        registration_failures=report.failures,
        evidence=replace(outcome.evidence, diagnostic=diagnostic or None),
    )


__all__ = [
    "ASSESSMENT_REASONS",
    "OutputAssessmentReason",
    "OutputRegistrationRecord",
    "OutputRegistrationReport",
    "SkillOutputAssessment",
    "apply_output_report",
    "assess_skill_outputs",
    "output_registration_report",
    "skill_tool_outcome",
]
