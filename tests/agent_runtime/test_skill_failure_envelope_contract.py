"""TASK-013 (C03): one redacted sample matrix across Creator/template, Review, import,
Runtime/Worker result judgment, failure_hint, and trusted result profiles.

真实边界：模板作为真实子进程运行；Review 检查器作为真实只读子进程运行；Console 导入校验
走真实 `validated_package`；Runtime/Worker 投影直接调用各自生产函数并共享
`skill_result_outcome`；不执行生产包、不复制真实凭据。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from muad_agent_core.agent.recovery import OpenWrites, PreparedFact
from muad_agent_core.failures import failure_hint
from muad_agent_core.sandbox import DevUnsafeRunner
from muad_agent_core.skill import (
    SandboxedSkillExecutor,
    SkillExecutionRequest,
    SkillExecutionResult,
    SkillExecutionStatus,
)
from muad_agent_core.skill.result_profiles import review_target_fingerprint, validate_result_profile
from muad_agent_core.tools import BusinessStatus, ToolResult, skill_result_outcome
from muad_agent_core.tools.outcome import tool_event_outcome
from muad_agent_runtime.application.skill_tools import _skill_tool_result
from muad_agent_worker.application.agentic.outputs import RegisteredSkillOutput
from muad_agent_worker.worker.agentic_skills import _result_text
from muad_console_platform.infrastructure.skill_validator import validated_package
from muad_contracts.skill_results import FrozenSkillResultContract
from muad_skill_sdk.skill_package import SkillPackage

from tests.tools.mssp_support import PATH_EVENT_TABLE, REPORT_DATE, running_mssp

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "skills" / "_templates" / "business-skill-python"
CREATOR = ROOT / "skills" / "self-skill-creator"
REVIEW = ROOT / "skills" / "self-skill-review" / "scripts" / "check.py"


@pytest.mark.integration
async def test_plain_text_daily_reports_do_not_leave_open_writes(tmp_path: Path) -> None:
    executor = SandboxedSkillExecutor(runner=DevUnsafeRunner(), dev_unsafe=True)
    writes = OpenWrites()
    targets = frozenset({"skill:daily-duty-report-mssp-local", "platform:smoke_platform"})
    files: list[Path] = []
    with running_mssp() as platform:
        # 沙箱会过滤 MSSP_BASE_URL，直接在测试包中绑定本次启动的服务。
        ready_dir = shutil.copytree(
            ROOT / "skills" / "daily-duty-report-mssp-local", tmp_path / "skill",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        config_path = ready_dir / "config/api_config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["base_url"] = platform.base_url
        config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        for company, flags in (("1001", ()), ("1002", ()), ("1001", ("--events-only",))):
            assert not list(writes.unresolved())
            call_id = "events" if flags else company
            writes.start(PreparedFact(call_id, "execute", call_id, "ADMIN", write_targets=targets))
            result = await executor.execute(SkillExecutionRequest(
                ready_dir=ready_dir, workspace_dir=tmp_path / "workspace",
                execution_id=call_id, input={}, timeout_sec=30, source="ADMIN", risk_level="normal",
                argv=("--company-id", company, "--date", REPORT_DATE, *flags),
            ))
            assert result.output_complete and result.result is None
            registered = _registered_report(result, files) if not flags else ()
            assert len(result.outputs) == len(registered)
            runtime = _skill_tool_result(result, [item.as_payload() for item in registered], call_id=call_id)
            worker = _result_text(result, outputs=registered, call_id=call_id)
            assert json.loads(runtime.content)["stdout"] == result.stdout
            assert (json.loads(worker.content)["stdout"] if registered else worker.content) == result.stdout
            for tool in (runtime, worker):
                assert isinstance(tool, ToolResult) and tool.outcome is not None
                assert tool.outcome.business_status is BusinessStatus.UNKNOWN
                assert tool.outcome.control.outcome_known
                assert not tool.outcome.retryable
            event = tool_event_outcome(runtime.outcome).model_dump(mode="json")
            writes.complete(call_id, {"tool_name": "execute", "handler_entered": True, "outcome": event})
        assert platform.stats()["counts"].get(PATH_EVENT_TABLE, 0) >= 3
    assert not list(writes.unresolved())
    assert files[0].name == files[1].name == "安全事件及威胁实体封堵列表-20261118.xlsx"
    assert files[0].read_bytes() != files[1].read_bytes()


def _registered_report(result: SkillExecutionResult, files: list[Path]) -> tuple[RegisteredSkillOutput, ...]:
    assert "未获取到企业微信群" in result.stdout
    output, = result.outputs
    files.append(output.path)
    assert not _skill_tool_result(result, ()).outcome.control.outcome_known
    registered = RegisteredSkillOutput(
        artifact_id=uuid.uuid4(), relative_path=output.relative_path, filename=output.path.name,
        media_type="application/octet-stream", size=output.size, checksum=output.checksum,
    )
    stale = replace(registered, checksum="sha256:" + "0" * 64)
    assert not _result_text(result, outputs=(stale,)).outcome.control.outcome_known
    return (registered,)


def test_only_host_verified_plain_text_closes_a_dispatch() -> None:
    result = SkillExecutionResult(
        status=SkillExecutionStatus.SUCCEEDED, exit_code=0, execution_started=True,
        stdout="plain text", stderr="warning", process_completed=True,
    )
    for sample in (
        replace(result, process_completed=False),
        replace(result, terminated_by_host=True),
        replace(result, exit_code=1),
        replace(result, execution_started=False),
        replace(result, platform_sessions={"attempts": [{"available": False}]}),
        replace(result, stderr='{"ok":false,"error":"failed"}'),
        replace(result, stderr='{"error":{"code":"ERROR"}}'),
        replace(result, stdout='log\n{"ok":false,'),
        replace(result, stderr='{"ok":false,'),
        replace(result, stderr='{"error":' + '[' * 2000),
        replace(result, stderr='{"ok":false,"error":{"code":"ERROR","message":"failed","retryable":false}}'),
        replace(result, output_truncated=True),
        replace(result, stdout="  "),
        replace(result, result={"ok": False}),
        replace(result, result={"error": "unknown"}),
        replace(result, status=SkillExecutionStatus.TIMED_OUT),
        replace(result, status=SkillExecutionStatus.CANCELLED),
    ):
        for tool in (_skill_tool_result(sample, ()), _result_text(sample)):
            assert isinstance(tool, ToolResult) and tool.outcome is not None
            assert not tool.outcome.control.outcome_known
    for tool in (_skill_tool_result(result, ()), _result_text(result)):
        assert isinstance(tool, ToolResult) and tool.outcome is not None
        assert tool.outcome.business_status is BusinessStatus.UNKNOWN
        assert tool.outcome.control.outcome_known


def _zip_directory(directory: Path) -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as handle:
        archive_path = Path(handle.name)
    try:
        with zipfile.ZipFile(archive_path, "w") as archive:
            for path in sorted(directory.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts:
                    archive.write(path, path.relative_to(directory).as_posix())
        return archive_path.read_bytes()
    finally:
        archive_path.unlink(missing_ok=True)


def _outcome_for(result: SkillExecutionResult):
    return skill_result_outcome(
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


def _assert_host_parity(result: SkillExecutionResult) -> tuple[dict[str, Any], dict[str, Any]]:
    runtime = _skill_tool_result(result, ())
    worker = _result_text(result)
    assert isinstance(worker, ToolResult)
    runtime_payload = json.loads(runtime.content)
    worker_payload = json.loads(worker.content)
    shared = _outcome_for(result)
    for outcome in (runtime.outcome, worker.outcome):
        assert outcome.business_status == shared.business_status
        assert outcome.failure_layer == shared.failure_layer
        assert outcome.error_code == shared.error_code
        assert outcome.error_message == shared.error_message
        assert outcome.retryable == shared.retryable
        assert outcome.control == shared.control
    assert runtime_payload.get("error") == worker_payload.get("error")
    if shared.error_code is not None:
        assert runtime_payload["error_code"] == worker_payload["error_code"] == shared.error_code
    return runtime_payload, worker_payload


def test_redacted_template_sample_agrees_across_creator_review_import_and_runtime(
    tmp_path: Path,
) -> None:
    package = SkillPackage.load(TEMPLATE)
    contract = package.manifest.invocation_contract
    assert contract is not None and contract.invocation == "argv"
    assert contract.contract_schema["required"] == ["company-id"]
    assert contract.contract_schema["properties"]["no-wecom-push"]["type"] == "boolean"

    with validated_package(_zip_directory(TEMPLATE)) as validated:
        assert validated.manifest.invocation_contract == contract
        assert validated.entrypoint == "scripts/run.py"

    reviewed = tmp_path / "business-skill-python-template"
    shutil.copytree(TEMPLATE, reviewed, ignore=shutil.ignore_patterns("__pycache__"))
    review = subprocess.run(
        [sys.executable, "-I", str(REVIEW), "--target", str(reviewed), "--format", "json"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert review.returncode == 0, review.stderr
    assert json.loads(review.stdout)["findings"] == []

    env = {key: value for key, value in os.environ.items() if key != "MUAD_SESSION_SOCKET"}
    completed = subprocess.run(
        [sys.executable, str(TEMPLATE / "scripts" / "run.py")],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert completed.returncode != 0 and completed.stdout.strip() == ""
    outcome = skill_result_outcome(
        status="FAILED",
        stderr=completed.stderr,
        exit_code=completed.returncode,
    )
    assert outcome.business_status is BusinessStatus.FAILED
    assert outcome.error_code == "INVALID_ARGUMENTS"
    assert outcome.retryable is True
    hint = failure_hint(outcome.error_code, locale="zh-CN", tool="execute")
    assert hint.known and hint.action_owner == "USER"
    assert "请求信息" in hint.title

    creator_text = (CREATOR / "SKILL.md").read_text(encoding="utf-8")
    assert '{"ok":false,"error":{"code":"非空稳定码"' in creator_text
    assert "CLI 解析失败" in creator_text


@pytest.mark.parametrize(
    ("stderr", "expected_code", "expected_retryable", "expected_message"),
    [
        (
            "log line\n"
            + json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": "PLATFORM_AUTH_REJECTED",
                        "message": "platform login failed",
                        "retryable": False,
                    },
                }
            ),
            "PLATFORM_AUTH_REJECTED",
            False,
            "platform login failed",
        ),
        (
            json.dumps(
                {
                    "ok": False,
                    "code": "PLATFORM_AUTH_REJECTED",
                    "message": "old top-level shape",
                }
            ),
            "SKILL_OUTPUT_CONTRACT_VIOLATION",
            False,
            None,
        ),
        (json.dumps({"ok": False}), "SKILL_OUTPUT_CONTRACT_VIOLATION", False, None),
        (
            json.dumps(
                {
                    "ok": False,
                    "error": {"code": "X", "message": "early", "retryable": True},
                }
            )
            + "\n"
            + json.dumps({"status": "completed"}),
            "SKILL_OUTPUT_CONTRACT_VIOLATION",
            False,
            None,
        ),
    ],
)
def test_runtime_worker_and_failure_hint_share_one_envelope_contract(
    stderr: str,
    expected_code: str,
    expected_retryable: bool,
    expected_message: str | None,
) -> None:
    result = SkillExecutionResult(
        status=SkillExecutionStatus.FAILED,
        stderr=stderr,
        exit_code=1,
    )
    runtime_payload, worker_payload = _assert_host_parity(result)
    error = runtime_payload["error"]
    assert error["code"] == worker_payload["error"]["code"] == expected_code
    assert error["retryable"] is expected_retryable
    if expected_message is not None:
        assert error["message"] == expected_message
    hint = failure_hint(expected_code, locale="zh-CN", tool="execute")
    assert hint.known and hint.title.strip() and hint.next_step.strip()
    if expected_code == "SKILL_OUTPUT_CONTRACT_VIOLATION":
        assert hint.action_owner == "ADMIN"
        assert "约定" in hint.title
    else:
        assert hint.action_owner == "ADMIN"
        assert "平台登录失败" in hint.title


def test_timeout_truncation_and_cancel_project_identically_on_runtime_and_worker() -> None:
    timeout = SkillExecutionResult(
        status=SkillExecutionStatus.TIMED_OUT,
        stderr="sleeping too long",
        exit_code=None,
    )
    timeout_payload, _ = _assert_host_parity(timeout)
    timeout_outcome = _outcome_for(timeout)
    assert timeout_outcome.business_status is BusinessStatus.TIMED_OUT
    assert timeout_outcome.error_code == "SKILL_EXECUTION_FAILED"
    assert timeout_outcome.retryable is False
    assert timeout_outcome.control.boundary_kind.value == "TIME"
    assert timeout_payload["error"]["code"] == "SKILL_EXECUTION_FAILED"

    truncated = SkillExecutionResult(
        status=SkillExecutionStatus.FAILED,
        stderr="",
        exit_code=1,
        output_truncated=True,
        output_notice="SKILL_STDOUT_LIMIT",
    )
    truncated_payload, _ = _assert_host_parity(truncated)
    truncated_outcome = _outcome_for(truncated)
    assert truncated_outcome.error_code == "SKILL_STDOUT_LIMIT"
    assert truncated_outcome.retryable is False
    assert truncated_outcome.control.boundary_kind.value == "OUTPUT"
    assert truncated_outcome.evidence.output_truncated is True
    assert truncated_payload["error"]["code"] == "SKILL_STDOUT_LIMIT"

    cancelled = SkillExecutionResult(
        status=SkillExecutionStatus.CANCELLED,
        stderr="stopped by host",
        exit_code=None,
    )
    cancelled_payload, _ = _assert_host_parity(cancelled)
    cancelled_outcome = _outcome_for(cancelled)
    assert cancelled_outcome.business_status is BusinessStatus.CANCELLED
    assert cancelled_outcome.is_failure is False
    assert "error" not in cancelled_payload


def test_trusted_result_contract_exit_one_is_business_result_not_failure(
    tmp_path: Path,
) -> None:
    from muad_agent_core.skill.contracts import SkillReviewTarget
    from muad_contracts.skill_results import SkillBusinessConclusion, SkillCallStatus

    target = tmp_path / "draft-target"
    target.mkdir()
    (target / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    fingerprint, files = review_target_fingerprint(target)
    contract = FrozenSkillResultContract(
        version=1,
        profile="skill-review",
        checksum="sha256:" + "a" * 64,
        entrypoint="scripts/check.py",
    )
    request = SkillExecutionRequest(
        ready_dir=ROOT / "skills" / "self-skill-review",
        input={},
        timeout_sec=30,
        result_contract=contract,
        review_target=SkillReviewTarget(target, "draft-id", 1, fingerprint, files),
    )
    report = json.dumps(
        {
            "target": str(target.resolve()),
            "summary": {
                "errors": 1,
                "warnings": 0,
                "files": files,
                "fingerprint": fingerprint,
            },
            "findings": [
                {
                    "rule": "SS-R001",
                    "severity": "error",
                    "file": "SKILL.md",
                    "line": 1,
                    "message": "demo finding",
                }
            ],
        }
    )
    passed = validate_result_profile(
        request,
        SkillExecutionResult(
            status=SkillExecutionStatus.FAILED,
            stdout=report,
            stderr="self-skill-review: 1 error(s), 0 warning(s)",
            exit_code=1,
        ),
        native=True,
    )
    assert passed.execution_status is SkillCallStatus.FAILED
    assert passed.contract_state.value == "PASSED"
    assert passed.profile_failure_cause is None
    assert passed.stdout == "" and passed.stderr == ""
    assert passed.result["reviewed_draft"]["draft_id"] == "draft-id"
    outcome = skill_result_outcome(
        status=str(passed.status),
        stdout=passed.stdout,
        stderr=passed.stderr,
        result=passed.result,
        exit_code=passed.exit_code,
        execution_status=passed.execution_status,
        business_conclusion=passed.business_conclusion,
        result_error_code=passed.result_error_code,
    )
    # 受信 review profile 的 exit 1 是已验证报告（findings 存在），不是缺失信封的契约违规。
    assert outcome.error_code == "SKILL_EXECUTION_FAILED"
    assert outcome.error_code != "SKILL_OUTPUT_CONTRACT_VIOLATION"
    assert outcome.review_progress is not None
    assert outcome.control.outcome_known is True
    assert outcome.retryable is False

    no_findings = json.dumps(
        {
            "target": str(target.resolve()),
            "summary": {
                "errors": 0,
                "warnings": 0,
                "files": files,
                "fingerprint": fingerprint,
            },
            "findings": [],
        }
    )
    clean = validate_result_profile(
        request,
        SkillExecutionResult(
            status=SkillExecutionStatus.SUCCEEDED,
            stdout=no_findings,
            stderr="",
            exit_code=0,
        ),
        native=True,
    )
    assert clean.execution_status is SkillCallStatus.COMPLETED
    assert clean.business_conclusion is SkillBusinessConclusion.SUCCEEDED

    invalid = validate_result_profile(
        request,
        SkillExecutionResult(
            status=SkillExecutionStatus.FAILED,
            stdout=json.dumps({"findings": []}),
            stderr="bad report",
            exit_code=1,
        ),
        native=True,
    )
    assert invalid.result_error_code == "SKILL_RESULT_INVALID"
    invalid_outcome = skill_result_outcome(
        status=str(invalid.status),
        stdout=invalid.stdout,
        stderr=invalid.stderr,
        result=invalid.result,
        exit_code=invalid.exit_code,
        execution_status=invalid.execution_status,
        business_conclusion=invalid.business_conclusion,
        result_error_code=invalid.result_error_code,
        profile_failure_cause=(
            invalid.profile_failure_cause.value
            if invalid.profile_failure_cause is not None
            else None
        ),
    )
    assert invalid_outcome.error_code == "SKILL_RESULT_INVALID"
    assert invalid_outcome.failure_layer.value == "TOOL"
    assert invalid_outcome.retryable is False
