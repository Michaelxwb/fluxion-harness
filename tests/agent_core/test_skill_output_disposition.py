"""Shared Skill output disposition matrix (FEAT-17 / INV-20~21)."""

from __future__ import annotations

from pathlib import Path

import pytest
from muad_agent_core.skill import (
    ASSESSMENT_REASONS,
    OutputFile,
    OutputRegistrationRecord,
    ProfileFailureCause,
    SkillExecutionResult,
    SkillExecutionStatus,
    SkillResultContractState,
    apply_output_report,
    assess_skill_outputs,
    output_registration_report,
)
from muad_agent_core.tools.outcome import (
    BusinessStatus,
    FailureLayer,
    RetryDisposition,
    skill_result_outcome,
)

pytestmark = pytest.mark.unit


def _output(name: str = "report.txt") -> OutputFile:
    return OutputFile(
        relative_path=name,
        size=4,
        checksum="sha256:" + "a" * 64,
        path=Path(name),
    )


def _result(**kwargs: object) -> SkillExecutionResult:
    defaults: dict[str, object] = {
        "status": SkillExecutionStatus.SUCCEEDED,
        "exit_code": 0,
        "process_completed": True,
        "terminated_by_host": False,
        "completion_proven": True,
    }
    defaults.update(kwargs)
    return SkillExecutionResult(**defaults)  # type: ignore[arg-type]


def test_assessment_reasons_are_closed() -> None:
    seen = {
        assess_skill_outputs(_result()).reason,
        assess_skill_outputs(
            _result(output_notice="SKILL_OUTPUT_PATH_INVALID")
        ).reason,
        assess_skill_outputs(
            _result(output_notice="SANDBOX_OUTPUT_LIMIT")
        ).reason,
        assess_skill_outputs(
            _result(
                status=SkillExecutionStatus.FAILED,
                contract_state=SkillResultContractState.FAILED,
            )
        ).reason,
        assess_skill_outputs(
            _result(
                output_notice="SKILL_STDOUT_LIMIT",
                output_truncated=True,
                contract_state=SkillResultContractState.UNVERIFIED_DUE_TO_TRUNCATION,
            )
        ).reason,
        assess_skill_outputs(
            _result(output_notice="SKILL_STDOUT_LIMIT", output_truncated=True)
        ).reason,
        assess_skill_outputs(
            _result(
                status=SkillExecutionStatus.FAILED,
                output_notice="SKILL_STDOUT_LIMIT",
                output_truncated=True,
                terminated_by_host=True,
            )
        ).reason,
        assess_skill_outputs(
            _result(status=SkillExecutionStatus.FAILED, exit_code=1)
        ).reason,
    }
    assert seen <= ASSESSMENT_REASONS


def test_stream_limit_natural_completion_is_registerable_and_remediable() -> None:
    assessment = assess_skill_outputs(
        _result(
            status=SkillExecutionStatus.FAILED,
            output_notice="SKILL_STDOUT_LIMIT",
            output_truncated=True,
        )
    )
    assert assessment.registerable is True
    assert assessment.remedy_eligible is True
    assert assessment.reason == "STDOUT_LIMIT_COMPLETE"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"terminated_by_host": True, "process_completed": False, "completion_proven": False},
        {"process_completed": False, "exit_code": 1, "completion_proven": False},
        {"exit_code": None, "completion_proven": False},
        {
            "contract_state": SkillResultContractState.UNVERIFIED_DUE_TO_TRUNCATION,
            "profile_failure_cause": ProfileFailureCause.TRUNCATION,
        },
        {
            "status": SkillExecutionStatus.FAILED,
            "contract_state": SkillResultContractState.FAILED,
            "profile_failure_cause": ProfileFailureCause.CONTRACT,
        },
    ],
)
def test_stdout_limit_without_proven_completion_or_verified_contract_is_diagnostic_only(
    kwargs: dict[str, object],
) -> None:
    assessment = assess_skill_outputs(
        _result(
            status=kwargs.pop("status", SkillExecutionStatus.FAILED),
            output_notice="SKILL_STDOUT_LIMIT",
            output_truncated=True,
            **kwargs,
        )
    )
    assert assessment.registerable is False
    assert assessment.remedy_eligible is False


@pytest.mark.parametrize(
    ("notice", "status"),
    [
        ("SKILL_OUTPUT_PATH_INVALID", SkillExecutionStatus.SUCCEEDED),
        ("SKILL_OUTPUT_PATH_INVALID", SkillExecutionStatus.FAILED),
        ("SANDBOX_OUTPUT_LIMIT", SkillExecutionStatus.SUCCEEDED),
        ("SANDBOX_OUTPUT_LIMIT", SkillExecutionStatus.FAILED),
    ],
)
def test_directory_path_failures_always_reject_even_on_success(
    notice: str, status: SkillExecutionStatus
) -> None:
    assessment = assess_skill_outputs(
        _result(
            status=status,
            output_notice=notice,
            contract_state=SkillResultContractState.PASSED,
            terminated_by_host=True,
        )
    )
    assert assessment.registerable is False
    assert assessment.remedy_eligible is False


def test_directory_limit_has_priority_over_stdout_limit() -> None:
    assessment = assess_skill_outputs(
        _result(
            status=SkillExecutionStatus.FAILED,
            output_notice="SANDBOX_OUTPUT_LIMIT",
            output_truncated=True,
        )
    )
    assert assessment.reason == "OUTPUT_DIRECTORY_LIMIT"
    assert assessment.registerable is False


def test_contract_failure_blocks_remediation_even_with_stream_limit() -> None:
    assessment = assess_skill_outputs(
        _result(
            status=SkillExecutionStatus.FAILED,
            output_notice="SKILL_STDOUT_LIMIT",
            output_truncated=True,
            contract_state=SkillResultContractState.FAILED,
            profile_failure_cause=ProfileFailureCause.CONTRACT,
        )
    )
    assert assessment.reason == "CONTRACT_FAILED"
    assert assessment.remedy_eligible is False


def test_normal_success_is_registerable() -> None:
    assessment = assess_skill_outputs(_result())
    assert assessment.registerable is True
    assert assessment.remedy_eligible is True
    assert assessment.reason == "OK"


def test_registration_report_requires_all_required_outputs() -> None:
    result = _result(
        status=SkillExecutionStatus.FAILED,
        output_notice="SKILL_STDOUT_LIMIT",
        output_truncated=True,
        outputs=(_output("a.txt"), _output("b.txt")),
    )
    complete = output_registration_report(
        result,
        (
            OutputRegistrationRecord("a.txt", "sha256:a", "art-a", "1"),
            OutputRegistrationRecord("b.txt", "sha256:b", "art-b", "1"),
        ),
        tool_call_id="call-1",
    )
    assert complete.required_count == 2
    assert complete.all_required_registered is True
    assert [(item.artifact_id, item.version) for item in complete.artifact_refs] == [
        ("art-a", "1"),
        ("art-b", "1"),
    ]
    assert complete.failures == ()

    partial = output_registration_report(
        result,
        (
            OutputRegistrationRecord("a.txt", "sha256:a", "art-a", "1"),
            OutputRegistrationRecord("b.txt", "sha256:b", error_code="ARTIFACT_WRITE_FAILED"),
        ),
        tool_call_id="call-1",
    )
    assert partial.required_count == 2
    assert partial.all_required_registered is False
    assert partial.artifact_refs == ()
    assert partial.failures == (
        {"relative_path": "b.txt", "error_code": "ARTIFACT_WRITE_FAILED"},
    )

    empty = output_registration_report(result, (), tool_call_id="call-1")
    assert empty.required_count == 2
    assert empty.all_required_registered is False
    assert empty.artifact_refs == ()
    assert len(empty.failures) == 2


def test_stream_limit_outcome_maps_to_accurate_error_and_diagnostic() -> None:
    outcome = skill_result_outcome(
        status="FAILED",
        stderr="stderr body should not become the message",
        exit_code=0,
        output_truncated=True,
        output_notice="SKILL_STDOUT_LIMIT",
    )
    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.failure_layer is FailureLayer.CONTENT
    assert outcome.error_code == "SKILL_STDOUT_LIMIT"
    assert "standard output or error output" in outcome.error_message
    assert outcome.retryable is False
    assert outcome.control.retry_disposition is RetryDisposition.BLOCK
    assert outcome.evidence.output_truncated is True
    assert outcome.evidence.diagnostic == {
        "output_truncated": True,
        "output_notice": "SKILL_STDOUT_LIMIT",
    }


def test_directory_limit_outcome_wins_even_when_status_was_success() -> None:
    outcome = skill_result_outcome(
        status="SUCCEEDED",
        result={"answer": 42},
        exit_code=0,
        output_truncated=False,
        output_notice="SANDBOX_OUTPUT_LIMIT",
    )
    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.failure_layer is FailureLayer.CONTENT
    assert outcome.error_code == "SANDBOX_OUTPUT_LIMIT"
    assert outcome.retryable is False
    assert outcome.evidence.diagnostic == {
        "output_truncated": False,
        "output_notice": "SANDBOX_OUTPUT_LIMIT",
    }


def test_truncation_induced_contract_invalid_keeps_stream_limit_as_primary() -> None:
    outcome = skill_result_outcome(
        status="FAILED",
        stderr="",
        exit_code=0,
        output_truncated=True,
        output_notice="SKILL_STDOUT_LIMIT",
        result_error_code="SKILL_RESULT_INVALID",
        profile_failure_cause="TRUNCATION",
    )
    assert outcome.error_code == "SKILL_STDOUT_LIMIT"
    assert outcome.evidence.diagnostic == {
        "output_truncated": True,
        "output_notice": "SKILL_STDOUT_LIMIT",
        "profile_failure_cause": "TRUNCATION",
        "result_error_code": "SKILL_RESULT_INVALID",
    }


def test_explicit_contract_failure_keeps_contract_primary_and_notice_as_diagnostic() -> None:
    outcome = skill_result_outcome(
        status="FAILED",
        stderr="",
        exit_code=0,
        output_truncated=True,
        output_notice="SKILL_STDOUT_LIMIT",
        result_error_code="SKILL_RESULT_INVALID",
        profile_failure_cause="CONTRACT",
    )
    assert outcome.error_code == "SKILL_RESULT_INVALID"
    assert outcome.failure_layer is FailureLayer.TOOL
    assert outcome.evidence.diagnostic == {
        "output_truncated": True,
        "output_notice": "SKILL_STDOUT_LIMIT",
        "profile_failure_cause": "CONTRACT",
        "result_error_code": "SKILL_RESULT_INVALID",
    }


def test_apply_output_report_attaches_neutral_refs_and_failures() -> None:
    result = _result(
        status=SkillExecutionStatus.FAILED,
        output_notice="SKILL_STDOUT_LIMIT",
        output_truncated=True,
        outputs=(_output("a.txt"),),
    )
    outcome = skill_result_outcome(
        status="FAILED",
        output_truncated=True,
        output_notice="SKILL_STDOUT_LIMIT",
    )
    report = output_registration_report(
        result,
        (OutputRegistrationRecord("a.txt", "sha256:" + "a" * 64, "art-a", "1"),),
        tool_call_id="call-9",
    )
    updated = apply_output_report(outcome, report)
    assert updated.required_count == 1
    assert updated.all_required_registered is True
    assert updated.artifact_refs[0].artifact_id == "art-a"
    assert updated.artifact_refs[0].tool_call_id == "call-9"
    assert updated.evidence.diagnostic["required_count"] == 1
    assert updated.evidence.diagnostic["all_required_registered"] is True
