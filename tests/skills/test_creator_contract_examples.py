"""Creator/模板契约示例与共享失败信封解析（TASK-011：C01）。

真实边界：模板 `scripts/run.py` 作为真实子进程运行（真实 argparse/HTTP/文件写入）；
失败输出交由 Runtime 共享的 `skill_result_outcome` 解析，不自行构造假解析器。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from muad_agent_core.skill.invocation import SkillInvocationError, validate_skill_invocation
from muad_agent_core.tools.outcome import skill_result_outcome
from muad_skill_sdk.skill_package import SkillPackage

ROOT = Path(__file__).resolve().parents[2]
CREATOR = ROOT / "skills" / "self-skill-creator"
TEMPLATE = ROOT / "skills" / "_templates" / "business-skill-python"
TEMPLATE_SCRIPT = TEMPLATE / "scripts" / "run.py"


def _base_env(**updates: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in {"MUAD_SESSION_SOCKET"}}
    env.update(updates)
    return env


def _last_stderr_json(stderr: str) -> dict:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    assert lines, "stderr must not be empty"
    payload = json.loads(lines[-1])
    assert isinstance(payload, dict)
    return payload


def test_template_contract_matches_script_and_documented_example() -> None:
    package = SkillPackage.load(TEMPLATE)
    contract = package.manifest.invocation_contract
    assert contract is not None
    assert contract.invocation == "argv"
    schema = contract.contract_schema
    assert schema["required"] == ["company-id"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["company-id"]["type"] == "string"
    assert schema["properties"]["company-id"]["pattern"] == "^[0-9]+$"
    assert schema["properties"]["no-wecom-push"]["type"] == "boolean"

    skill_md = (TEMPLATE / "SKILL.md").read_text(encoding="utf-8")
    match = re.search(r"argv=(\[[^\]]+\])", skill_md)
    assert match is not None
    example_argv = json.loads(match.group(1))
    validate_skill_invocation(
        contract, input_data={}, argv=example_argv, phase="rendered"
    )

    with pytest.raises(SkillInvocationError):
        validate_skill_invocation(contract, input_data={}, argv=[], phase="shape")
    with pytest.raises(SkillInvocationError):
        validate_skill_invocation(
            contract,
            input_data={},
            argv=["--company-id", "22921947", "--no-wecom-push=true"],
            phase="shape",
        )
    with pytest.raises(SkillInvocationError):
        validate_skill_invocation(
            contract,
            input_data={},
            argv=["--company-id", "abc"],
            phase="rendered",
        )


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--company-id", "abc"],
        ["--company-id", "٢٢٩٢١٩٤٧"],
        ["--company-id", "22921947", "--no-wecom-push=true"],
        ["--company-id", "22921947", "extra"],
        ["--unknown"],
    ],
)
def test_template_cli_parse_failures_use_shared_failure_envelope(
    argv: list[str],
) -> None:
    completed = subprocess.run(
        [sys.executable, str(TEMPLATE_SCRIPT), *argv],
        capture_output=True,
        text=True,
        env=_base_env(),
        timeout=30,
        check=False,
    )
    assert completed.returncode != 0
    assert completed.stdout.strip() == ""
    payload = _last_stderr_json(completed.stderr)
    assert payload["ok"] is False
    error = payload["error"]
    assert error["code"] == "INVALID_ARGUMENTS"
    assert set(error) == {"code", "message", "retryable"}
    assert isinstance(error["message"], str) and error["message"]
    assert isinstance(error["retryable"], bool)

    outcome = skill_result_outcome(
        status="FAILED",
        stderr=completed.stderr,
        exit_code=completed.returncode,
    )
    assert outcome.error_code == "INVALID_ARGUMENTS"
    assert outcome.error_message == error["message"]
    assert outcome.retryable is error["retryable"]


class _FakePlatform(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        payload = json.dumps({"code": 0, "path": self.path}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return None


def _start_fake_platform() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakePlatform)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def test_template_success_writes_deliverable_and_missing_write_never_claims_success(
    tmp_path: Path,
) -> None:
    server, base_url = _start_fake_platform()
    try:
        state_file = tmp_path / "state.json"
        state_file.write_text(
            json.dumps(
                {
                    "platforms": {
                        "example_platform": {
                            "cookies": [{"name": "sid", "value": "test"}],
                            "requestProfile": {"baseUrl": base_url},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        output_dir = tmp_path / "outputs"
        completed = subprocess.run(
            [
                sys.executable,
                str(TEMPLATE_SCRIPT),
                "--company-id",
                "22921947",
                "--no-wecom-push",
            ],
            capture_output=True,
            text=True,
            env=_base_env(
                MUAD_LOCAL_SESSION_STATE=str(state_file),
                SKILL_OUTPUT_DIR=str(output_dir),
            ),
            timeout=30,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        stdout_payload = json.loads(completed.stdout)
        assert stdout_payload["ok"] is True
        assert stdout_payload["companyId"] == "22921947"
        assert stdout_payload["wecomPush"] is False
        deliverable = json.loads((output_dir / "result.json").read_text(encoding="utf-8"))
        assert deliverable["status"] == 200

        # 未配置 SKILL_OUTPUT_DIR 时成功摘要不得声称写入了 result.json。
        no_output = subprocess.run(
            [sys.executable, str(TEMPLATE_SCRIPT), "--company-id", "22921947"],
            capture_output=True,
            text=True,
            env={
                key: value
                for key, value in _base_env(
                    MUAD_LOCAL_SESSION_STATE=str(state_file)
                ).items()
                if key != "SKILL_OUTPUT_DIR"
            },
            timeout=30,
            check=False,
        )
        assert no_output.returncode == 0, no_output.stderr
        no_output_payload = json.loads(no_output.stdout)
        assert no_output_payload["ok"] is True
        assert "result.json" not in no_output.stdout
        assert "artifact" not in no_output_payload

        # 必要交付物写入失败（输出路径是普通文件）必须失败且 stdout 不报成功。
        blocker = tmp_path / "not-a-directory"
        blocker.write_text("occupied", encoding="utf-8")
        failed = subprocess.run(
            [sys.executable, str(TEMPLATE_SCRIPT), "--company-id", "22921947"],
            capture_output=True,
            text=True,
            env=_base_env(
                MUAD_LOCAL_SESSION_STATE=str(state_file),
                SKILL_OUTPUT_DIR=str(blocker),
            ),
            timeout=30,
            check=False,
        )
        assert failed.returncode != 0
        assert failed.stdout.strip() == ""
        error_payload = _last_stderr_json(failed.stderr)
        assert error_payload["ok"] is False
        assert error_payload["error"]["code"] == "SKILL_EXECUTION_FAILED"
        assert "未交付" in error_payload["error"]["message"]
        outcome = skill_result_outcome(
            status="FAILED",
            stderr=failed.stderr,
            exit_code=failed.returncode,
        )
        assert outcome.error_code == "SKILL_EXECUTION_FAILED"
        assert outcome.business_status.value == "FAILED"
    finally:
        server.shutdown()
        server.server_close()


def test_creator_docs_and_references_share_the_failure_envelope_contract() -> None:
    skill_md = (CREATOR / "SKILL.md").read_text(encoding="utf-8")
    envelope_example = (
        '{"ok":false,"error":{"code":"非空稳定码","message":"安全可读文案","retryable":true|false}}'
    )
    assert envelope_example in skill_md
    for needle in (
        "CLI 解析失败",
        "大结果输出有界摘要",
        "必要交付物写入失败",
        "不得报成功或已交付",
        "`os.replace` 原子替换",
        "业务配置/密钥",
    ):
        assert needle in skill_md

    template_skill_md = (TEMPLATE / "SKILL.md").read_text(encoding="utf-8")
    example_match = re.search(r'\{"ok":false,"error":\{[^\n]+\}\}', template_skill_md)
    assert example_match is not None
    example = json.loads(example_match.group(0))
    assert example["ok"] is False
    assert set(example["error"]) == {"code", "message", "retryable"}
    assert example["error"]["code"]
    assert isinstance(example["error"]["message"], str) and example["error"]["message"]
    assert isinstance(example["error"]["retryable"], bool)
    outcome = skill_result_outcome(
        status="FAILED",
        stderr=json.dumps(example, ensure_ascii=False),
        exit_code=1,
    )
    assert outcome.error_code == example["error"]["code"]
    assert outcome.error_message == example["error"]["message"]
    assert outcome.retryable is example["error"]["retryable"]

    session_manager = (CREATOR / "references" / "session-manager.md").read_text(
        encoding="utf-8"
    )
    for needle in (
        '"ok": False',
        '"error": {',
        '"code": code',
        '"message":',
        '"retryable": retryable',
        "_emit_error",
        "argparse",
        "INVALID_ARGUMENTS",
    ):
        assert needle in session_manager

    invocation = (CREATOR / "references" / "invocation-contract.md").read_text(
        encoding="utf-8"
    )
    for needle in ("CLI 解析失败", "INVALID_ARGUMENTS", "存在型开关", "required"):
        assert needle in invocation

    output_dir = (CREATOR / "references" / "skill-output-dir.md").read_text(
        encoding="utf-8"
    )
    for needle in (
        "atomic_write_json",
        "os.replace",
        "LOCK_STALE_SEC",
        "revision",
        "result.json",
        "不得先打印成功",
        "业务密钥与平台凭据边界",
    ):
        assert needle in output_dir
