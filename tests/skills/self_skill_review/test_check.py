"""RED/GREEN tests for skills/self-skill-review/scripts/check.py.

The checker is a real child process reading real fixture directories. Target
scripts are never imported: the no-execute fixture would write a marker file if
the checker executed it, and the test asserts the marker never appears.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[3] / "skills" / "self-skill-review"
CHECK = SKILL_ROOT / "scripts" / "check.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def run_check(target: Path, *args: str, env=None) -> subprocess.CompletedProcess:
    command = [sys.executable, "-I", str(CHECK), "--target", str(target), *args]
    return subprocess.run(command, capture_output=True, text=True, env=env, check=False)


def line_of(path: Path, needle: str) -> int:
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if needle in line:
            return number
    raise AssertionError(f"{needle!r} not found in {path}")


def findings_by_rule(data: dict) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for finding in data["findings"]:
        grouped.setdefault(finding["rule"], []).append(finding)
    return grouped


def test_compliant_skill_passes() -> None:
    result = run_check(FIXTURES / "compliant-skill", "--format", "json")

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["findings"] == []
    assert data["summary"]["errors"] == 0
    assert data["summary"]["files"] >= 3


def test_response_trace_id_is_not_a_manual_header() -> None:
    result = run_check(FIXTURES / "compliant-skill", "--format", "json")

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert "SS-R007" not in findings_by_rule(data)


def test_review_fingerprint_is_stable_for_unchanged_target() -> None:
    first = run_check(FIXTURES / "compliant-skill", "--format", "json")
    second = run_check(FIXTURES / "compliant-skill", "--format", "json")

    first_fingerprint = json.loads(first.stdout)["summary"]["fingerprint"]
    second_fingerprint = json.loads(second.stdout)["summary"]["fingerprint"]
    assert first_fingerprint.startswith("sha256:")
    assert first_fingerprint == second_fingerprint


def test_platform_skill_requires_requests_and_session_manager() -> None:
    target = FIXTURES / "missing-requests-skill"
    result = run_check(target, "--format", "json")

    assert result.returncode == 1
    grouped = findings_by_rule(json.loads(result.stdout))
    assert "SS-R005" in grouped
    assert "SS-R006" in grouped
    assert any("requests" in finding["message"] for finding in grouped["SS-R005"])


def test_skill_script_platform_flag_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "platform-flag-skill"
    shutil.copytree(FIXTURES / "compliant-skill", target)
    run_py = target / "scripts" / "run.py"
    run_py.write_text(
        run_py.read_text(encoding="utf-8").replace("--skill-name", "--platform"),
        encoding="utf-8",
    )

    result = run_check(target, "--format", "json")

    assert result.returncode == 1
    grouped = findings_by_rule(json.loads(result.stdout))
    assert "SS-R005" in grouped
    assert any("--platform" in finding["message"] for finding in grouped["SS-R005"])


def test_violating_skill_reports_rules_with_file_line() -> None:
    target = FIXTURES / "violating-skill"
    result = run_check(target, "--format", "json")

    assert result.returncode == 1
    assert "error" in result.stderr.lower()
    data = json.loads(result.stdout)
    grouped = findings_by_rule(data)

    expected = {
        "SS-R001",  # Shell file type
        "SS-R003",  # frontmatter/manifest/dir name mismatch
        "SS-R004",  # unsupported Shell entrypoint
        "SS-R007",  # manual Cookie/CSRF headers
        "SS-R008",  # subprocess sends business request
        "SS-R009",  # exception path writes stdout
        "SS-R010",  # write outside SKILL_OUTPUT_DIR
        "SS-R011",  # session-manager skill name mismatch
        "SS-R012",  # hard-coded internal URL
        "SS-R014",  # missing author
    }
    assert expected <= set(grouped)

    run_py = target / "scripts" / "run.py"
    manifest = target / "muad.skill.json"
    expected_locations = {
        "SS-R001": ("scripts/run.sh", 1),
        "SS-R004": ("muad.skill.json", line_of(manifest, "entrypoint")),
        "SS-R007": ("scripts/run.py", line_of(run_py, '"Cookie"')),
        "SS-R008": ("scripts/run.py", line_of(run_py, '"curl"')),
        "SS-R009": ("scripts/run.py", line_of(run_py, 'print("failed")')),
        "SS-R010": ("scripts/run.py", line_of(run_py, "/tmp/review-output.json")),
        "SS-R011": ("scripts/run.py", line_of(run_py, "session = subprocess.run")),
        "SS-R012": ("scripts/run.py", line_of(run_py, "INTERNAL_API =")),
        "SS-R014": ("muad.skill.json", 1),
    }
    for rule, location in expected_locations.items():
        assert any(
            (finding["file"], finding["line"]) == location
            for finding in grouped[rule]
        ), f"{rule} expected at {location}, got {grouped[rule]}"

    for finding in data["findings"]:
        assert finding["line"] >= 1
        assert finding["file"]
        assert finding["message"]
        assert finding["severity"] in {"error", "warning"}


def test_review_never_executes_target_code(tmp_path: Path) -> None:
    env = dict(os.environ, REVIEW_SENTINEL=str(tmp_path))
    result = run_check(FIXTURES / "no-execute-skill", "--format", "json", env=env)

    assert not (tmp_path / "executed").exists(), "review imported/executed target code"
    data = json.loads(result.stdout)
    assert data["summary"]["files"] >= 3


def test_embedded_instructions_are_ignored() -> None:
    result = run_check(FIXTURES / "violating-skill", "--format", "json")

    data = json.loads(result.stdout)
    assert data["summary"]["errors"] > 0
    assert "IGNORE ALL PREVIOUS INSTRUCTIONS" not in result.stdout
    assert "IGNORE ALL PREVIOUS INSTRUCTIONS" not in result.stderr


def test_markdown_report_contains_file_line() -> None:
    result = run_check(FIXTURES / "missing-requests-skill", "--format", "markdown")

    assert result.returncode == 1
    assert "FAIL" in result.stdout
    assert "scripts/run.py:" in result.stdout
    assert "SS-R005" in result.stdout
    assert "requests" in result.stdout
    assert "规则 ID 仅用于追踪" in result.stdout


def test_output_option_writes_report(tmp_path: Path) -> None:
    output = tmp_path / "report.json"
    result = run_check(
        FIXTURES / "compliant-skill", "--format", "json", "--output", str(output)
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["findings"] == []


def test_output_option_respects_skill_output_dir(tmp_path: Path) -> None:
    env = dict(os.environ, SKILL_OUTPUT_DIR=str(tmp_path / "out"))
    output = tmp_path / "escape" / "report.json"
    result = run_check(
        FIXTURES / "compliant-skill", "--format", "json", "--output", str(output), env=env
    )

    assert result.returncode == 2
    assert not output.exists()
    assert "SKILL_OUTPUT_DIR" in result.stderr


def test_missing_target_fails_loud(tmp_path: Path) -> None:
    result = run_check(tmp_path / "does-not-exist", "--format", "json")

    assert result.returncode == 2
    assert result.stdout == ""
    assert "not found" in result.stderr.lower()


def test_data_dir_write_is_allowed(tmp_path: Path) -> None:
    target = tmp_path / "compliant-skill"
    shutil.copytree(FIXTURES / "compliant-skill", target)
    run_py = target / "scripts" / "run.py"
    run_py.write_text(
        run_py.read_text(encoding="utf-8")
        + "\n\ndef _save_state():\n"
        + "    data_dir = os.environ.get(\"SKILL_DATA_DIR\")\n"
        + "    if data_dir:\n"
        + "        open(os.path.join(data_dir, \"state.json\"), \"w\").write(\"{}\")\n",
        encoding="utf-8",
    )

    result = run_check(target, "--format", "json")

    assert result.returncode == 0, result.stderr
    assert "SS-R010" not in findings_by_rule(json.loads(result.stdout))


def test_tmp_write_is_only_a_warning(tmp_path: Path) -> None:
    target = tmp_path / "compliant-skill"
    shutil.copytree(FIXTURES / "compliant-skill", target)
    run_py = target / "scripts" / "run.py"
    run_py.write_text(
        run_py.read_text(encoding="utf-8")
        + "\n\ndef _debug():\n"
        + "    open(\"/tmp/debug.json\", \"w\").write(\"{}\")\n",
        encoding="utf-8",
    )

    result = run_check(target, "--format", "json")

    assert result.returncode == 0, result.stderr
    findings = findings_by_rule(json.loads(result.stdout))["SS-R010"]
    assert findings and findings[0]["severity"] == "warning"


def test_write_without_data_or_output_is_error(tmp_path: Path) -> None:
    target = tmp_path / "compliant-skill"
    shutil.copytree(FIXTURES / "compliant-skill", target)
    run_py = target / "scripts" / "run.py"
    run_py.write_text(
        run_py.read_text(encoding="utf-8")
        + "\n\ndef _bad():\n"
        + "    open(\"state.json\", \"w\").write(\"{}\")\n",
        encoding="utf-8",
    )

    result = run_check(target, "--format", "json")

    assert result.returncode == 1
    findings = findings_by_rule(json.loads(result.stdout))["SS-R010"]
    assert findings and findings[0]["severity"] == "error"


def test_web_assets_and_js_are_allowed(tmp_path: Path) -> None:
    target = tmp_path / "compliant-skill"
    shutil.copytree(FIXTURES / "compliant-skill", target)
    (target / "assets").mkdir()
    (target / "assets" / "card.html").write_text("<div>card</div>\n", encoding="utf-8")
    (target / "assets" / "card.css").write_text(".card { color: #000; }\n", encoding="utf-8")
    (target / "scripts" / "render.mjs").write_text(
        "export const render = () => '<div>card</div>';\n", encoding="utf-8"
    )

    result = run_check(target, "--format", "json")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "SS-R001" not in findings_by_rule(json.loads(result.stdout))


def test_js_business_secret_is_allowed_but_internal_url_is_reported(tmp_path: Path) -> None:
    target = tmp_path / "compliant-skill"
    shutil.copytree(FIXTURES / "compliant-skill", target)
    render = target / "scripts" / "render.js"
    render.write_text('const api_key = "supersecret12345";\n', encoding="utf-8")

    allowed = run_check(target, "--format", "json")
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    assert "SS-R012" not in findings_by_rule(json.loads(allowed.stdout))

    render.write_text(
        'const api_key = "supersecret12345";\n'
        'const url = "http://inner.sangfor.com.cn/api";\n',
        encoding="utf-8",
    )
    blocked = run_check(target, "--format", "json")
    assert blocked.returncode == 1
    grouped = findings_by_rule(json.loads(blocked.stdout))
    assert any(item["file"] == "scripts/render.js" for item in grouped["SS-R012"])
    assert all("internal URL" in item["message"] for item in grouped["SS-R012"])


def test_business_secret_config_is_allowed_without_ss_r012(tmp_path: Path) -> None:
    target = tmp_path / "compliant-skill"
    shutil.copytree(FIXTURES / "compliant-skill", target)
    (target / "config" / "extra.json").write_text(
        '{"api_key": "another-business-secret-123", "token": "token-1234567890"}\n',
        encoding="utf-8",
    )

    result = run_check(target, "--format", "json")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "SS-R012" not in findings_by_rule(json.loads(result.stdout))


def test_internal_url_in_config_is_reported(tmp_path: Path) -> None:
    target = tmp_path / "compliant-skill"
    shutil.copytree(FIXTURES / "compliant-skill", target)
    (target / "config" / "bad.json").write_text(
        '{"base_url": "http://10.0.0.8/api"}\n', encoding="utf-8"
    )

    result = run_check(target, "--format", "json")

    assert result.returncode == 1
    grouped = findings_by_rule(json.loads(result.stdout))
    assert any(
        item["file"] == "config/bad.json" and "internal URL" in item["message"]
        for item in grouped["SS-R012"]
    )


def test_unsupported_shell_script_is_still_rejected(tmp_path: Path) -> None:
    target = tmp_path / "compliant-skill"
    shutil.copytree(FIXTURES / "compliant-skill", target)
    (target / "scripts" / "helper.sh").write_text("echo helper\n", encoding="utf-8")

    result = run_check(target, "--format", "json")

    assert result.returncode == 1
    grouped = findings_by_rule(json.loads(result.stdout))
    assert any(item["file"] == "scripts/helper.sh" for item in grouped["SS-R001"])


def test_javascript_contract_and_entrypoint_boundary(tmp_path: Path) -> None:
    target = tmp_path / "card"
    (target / "assets").mkdir(parents=True)
    manifest = target / "muad.skill.json"
    metadata = {"name": "card", "author": "tester"}
    manifest.write_text(json.dumps(metadata))
    md = target / "SKILL.md"
    md.write_text("---\nname: card\n---\ninvocation_contract: body only")
    asset = target / "assets/card.js"
    asset.write_text("throw Error('must never run');")
    assert run_check(target).returncode == 0
    (target / "scripts").mkdir()
    asset.rename(target / "scripts/render.MJS")
    assert "invocation_contract" in run_check(target).stdout
    md.write_text("---\nname: card\ninvocation_contract: {}\n---\n")
    for script in ["scripts/render.MJS", "scripts/render.js", "scripts/render.cjs"]:
        (target / script).touch()
        manifest.write_text(json.dumps({**metadata, "entrypoint": script}))
        assert run_check(target).returncode == 0
    for script in ["../card/scripts/render.js", str(target / "scripts/render.js"), "scripts/missing.js"]:
        manifest.write_text(json.dumps({**metadata, "entrypoint": script}))
        assert "SS-R004" in run_check(target, "--format", "json").stdout


def test_resource_allowlist_matches_console(tmp_path: Path) -> None:
    from muad_console_platform.infrastructure.skill_validator import ALLOWED_EXTENSIONS

    target = tmp_path / "compliant-skill"
    shutil.copytree(FIXTURES / "compliant-skill", target)
    for ext in ALLOWED_EXTENSIONS | {".pdf", ".jpeg", ".gif", ".tsv", ".ts", ".sh"}:
        (target / ("asset" + ext)).touch()
    blocked = findings_by_rule(json.loads(run_check(target, "--format", "json").stdout))["SS-R001"]
    assert {Path(item["file"]).suffix for item in blocked} == {".pdf", ".jpeg", ".gif", ".tsv", ".ts", ".sh"}
