"""Shared Skill output registration/remediation eligibility (design FEAT-17).

Pure decision only: Runtime and Worker both consume this exact function so a
directory/path limit or unverified contract can never be bypassed by a host
specific condition (such as status == SUCCEEDED).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Final, Literal

from ..tools.outcome import ExecutionOutcome, FailureArtifactRef
from .contracts import (
    SANDBOX_OUTPUT_LIMIT,
    SKILL_OUTPUT_PATH_INVALID,
    SKILL_STDOUT_LIMIT,
    SkillExecutionResult,
    SkillExecutionStatus,
    SkillResultContractState,
)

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
]
