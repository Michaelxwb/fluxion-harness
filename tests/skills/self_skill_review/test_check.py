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
    return subprocess.run(command, capture_output=True, text=True, env=env, check=False, timeout=5)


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


def _make_skill(
    tmp_path: Path,
    *,
    name: str = "demo-skill",
    contract: str | None = None,
    script: str = "print('{}')\n",
    skill_body: str = "# Demo\n",
) -> Path:
    target = tmp_path / name
    (target / "scripts").mkdir(parents=True)
    (target / "muad.skill.json").write_text(
        json.dumps(
            {
                "name": name,
                "author": "tester",
                "version": "0.1.0",
                "entrypoint": "scripts/run.py",
            }
        ),
        encoding="utf-8",
    )
    if contract is None:
        contract = (
            "invocation_contract:\n"
            "  version: 1\n"
            "  invocation: argv\n"
            "  schema:\n"
            "    type: object\n"
            "    properties: {}\n"
            "    required: []\n"
            "    additionalProperties: false\n"
        )
    (target / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: demo\n{contract}---\n{skill_body}",
        encoding="utf-8",
    )
    (target / "scripts" / "run.py").write_text(script, encoding="utf-8")
    return target


def test_ss_r015_checks_explicit_failure_envelopes_in_ordinary_branches(tmp_path: Path) -> None:
    script = """import json, sys
def main():
    params = sys.argv[1:]
    if not params:
        print(json.dumps({"ok": False}), file=sys.stderr)
        sys.exit(1)
    if params == ["dry-run"]:
        info = {"debug": True}
        print(json.dumps(info), file=sys.stderr)
        info = {"ok": False}
        sys.exit(0)
    if params == ["valid"]:
        print(json.dumps({"ok": True}))
    else:
        error = {"ok": False}
        sys.stderr.write(json.dumps(error) + "\\n")
        error = {"debug": True}
        print("done", file=sys.stderr)
        return 1

if __name__ == "__main__":
    sys.exit(main())
"""
    target = _make_skill(tmp_path, script=script)
    result = run_check(target, "--format", "json")
    assert result.returncode == 1
    findings = json.loads(result.stdout)["findings"]
    assert [(item["rule"], item["line"], item["severity"]) for item in findings] == [
        ("SS-R015", 5, "error"), ("SS-R015", 16, "error"),
    ]

    corrected = script.replace(
        '{"ok": False}',
        '{"ok": False, "error": {"code": "INVALID_INPUT", "message": "bad input", "retryable": False}}',
    )
    (target / "scripts/run.py").write_text(corrected, encoding="utf-8")
    assert json.loads(run_check(target, "--format", "json").stdout)["findings"] == []

    overwritten = corrected.replace('print("done",', 'print(json.dumps(error),')
    (target / "scripts/run.py").write_text(overwritten, encoding="utf-8")
    findings = json.loads(run_check(target, "--format", "json").stdout)["findings"]
    assert [(item["rule"], item["line"]) for item in findings] == [("SS-R015", 18)]


def test_ss_r015_requires_parseable_failure_envelope_with_wrapping_support(tmp_path: Path) -> None:
    bad = _make_skill(
        tmp_path,
        name="bad-envelope",
        script=(
            "import json, sys\n"
            "def main():\n    return 0\n"
            "if __name__ == '__main__':\n"
            "    try:\n        sys.exit(main())\n"
            "    except Exception:\n"
            "        print(json.dumps({'ok': False}), file=sys.stderr)\n"
            "        sys.exit(1)\n"
        ),
    )
    data = json.loads(run_check(bad, "--format", "json").stdout)
    findings = findings_by_rule(data)["SS-R015"]
    assert findings and findings[0]["severity"] == "error"
    assert "error" in findings[0]["message"]
    assert "fix:" in findings[0]["message"]

    plain = _make_skill(
        tmp_path,
        name="plain-stderr",
        script=(
            "import sys\n"
            "if __name__ == '__main__':\n"
            "    try:\n        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        print('failed', file=sys.stderr)\n"
            "        sys.exit(1)\n"
        ),
    )
    plain_findings = findings_by_rule(json.loads(run_check(plain, "--format", "json").stdout))
    assert any(item["severity"] == "error" for item in plain_findings["SS-R015"])

    wrapped = _make_skill(
        tmp_path,
        name="wrapped-envelope",
        script=(
            "import json, sys\n"
            "def _emit_error(code, message):\n"
            "    payload = {'ok': False, 'error': {'code': code, 'message': message,"
            " 'retryable': False}}\n"
            "    print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)\n"
            "def main():\n    return 0\n"
            "if __name__ == '__main__':\n"
            "    try:\n        sys.exit(main())\n"
            "    except Exception as error:\n"
            "        _emit_error('DEMO_FAILED', str(error))\n"
            "        sys.exit(1)\n"
        ),
    )
    assert "SS-R015" not in findings_by_rule(json.loads(run_check(wrapped, "--format", "json").stdout))

    dynamic = _make_skill(
        tmp_path,
        name="dynamic-envelope",
        script=(
            "import json, sys\n"
            "def build_error():\n    return {'ok': False, 'error': {'code': 'X'}}\n"
            "if __name__ == '__main__':\n"
            "    try:\n        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        print(json.dumps(build_error()), file=sys.stderr)\n"
            "        sys.exit(1)\n"
        ),
    )
    dynamic_report = json.loads(run_check(dynamic, "--format", "json").stdout)
    dynamic_findings = findings_by_rule(dynamic_report)["SS-R015"]
    assert dynamic_findings and dynamic_findings[0]["severity"] == "warning"

    delegated = _make_skill(
        tmp_path,
        name="delegated-envelope",
        script=(
            "import sys\n"
            "from external_pkg import external_fail\n"
            "if __name__ == '__main__':\n"
            "    try:\n        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        external_fail()\n"
            "        sys.exit(1)\n"
        ),
    )
    delegated_report = json.loads(run_check(delegated, "--format", "json").stdout)
    delegated_findings = findings_by_rule(delegated_report)["SS-R015"]
    assert delegated_findings and delegated_findings[0]["severity"] == "warning"


def test_ss_r016_accepts_indentless_required_sequence(tmp_path: Path) -> None:
    contract = """invocation_contract:
  version: 1
  invocation: argv
  schema:
    type: object
    properties:
      company-id:
        type: string
      dry-run:
        type: boolean
    required:
    # YAML permits the dash at the same indentation as the key.
    - company-id
    additionalProperties: false
"""
    script = """import argparse
parser = argparse.ArgumentParser()
parser.add_argument("--company-id", required=True)
parser.add_argument("--dry-run", action="store_true")
args = parser.parse_args()
"""
    good = _make_skill(tmp_path, name="indentless", contract=contract, script=script)
    assert "SS-R016" not in findings_by_rule(json.loads(run_check(good, "--format", "json").stdout))
    bad = _make_skill(
        tmp_path, name="missing-required", contract=contract, script=script.replace(", required=True", ""),
    )
    errors = findings_by_rule(json.loads(run_check(bad, "--format", "json").stdout))["SS-R016"]
    assert len(errors) == 1 and "required mismatch" in errors[0]["message"]


def test_ss_r016_detects_channel_option_required_and_boolean_contradictions(tmp_path: Path) -> None:
    contract = (
        "invocation_contract:\n"
        "  version: 1\n"
        "  invocation: argv\n"
        "  schema:\n"
        "    type: object\n"
        "    properties:\n"
        "      company-id:\n"
        "        type: string\n"
        "      no-wecom-push:\n"
        "        type: boolean\n"
        "    required: [company-id]\n"
        "    additionalProperties: false\n"
    )
    good = _make_skill(
        tmp_path,
        name="good-contract",
        contract=contract,
        script=(
            "import argparse\n"
            "def main():\n"
            "    parser = argparse.ArgumentParser()\n"
            "    parser.add_argument('--company-id', required=True)\n"
            "    parser.add_argument('--no-wecom-push', action='store_true')\n"
            "    return parser.parse_args()\n"
        ),
    )
    assert "SS-R016" not in findings_by_rule(json.loads(run_check(good, "--format", "json").stdout))

    for name, script in (
        ("dynamic", "for name in contract:\n    parser.add_argument(f'--{name}', required=name in required)"),
        ("aliases", "parser.add_argument('-c', '--company-id', required=req)\n"
                    "parser.add_argument('--no-wecom-push', '-n', action=flag)"),
    ):
        target = _make_skill(tmp_path, name=name, contract=contract, script=script)
        assert "SS-R016" not in findings_by_rule(json.loads(run_check(target, "--format", "json").stdout))

    mixed = _make_skill(
        tmp_path, name="mixed", contract=contract,
        script="parser.add_argument(*options)\nparser.add_argument('position')\n"
               "parser.add_argument('--extra')\nparser.add_argument('--company-id')\n",
    )
    mixed_errors = findings_by_rule(json.loads(run_check(mixed, "--format", "json").stdout))["SS-R016"]
    messages = " ".join(item["message"] for item in mixed_errors)
    assert "positional" in messages and "extra" in messages and "required mismatch" in messages
    assert "no-wecom-push" not in messages

    bad = _make_skill(
        tmp_path,
        name="bad-contract",
        contract=contract,
        script=(
            "import argparse\n"
            "def main():\n"
            "    parser = argparse.ArgumentParser()\n"
            "    parser.add_argument('--company-id')\n"
            "    parser.add_argument('--no-wecom-push')\n"
            "    parser.add_argument('--extra')\n"
            "    return parser.parse_args()\n"
        ),
    )
    findings = findings_by_rule(json.loads(run_check(bad, "--format", "json").stdout))["SS-R016"]
    assert findings and all(item["severity"] == "error" for item in findings)
    messages = " ".join(item["message"] for item in findings)
    assert "required mismatch" in messages
    assert "boolean" in messages
    assert "undeclared" in messages

    stdin_mismatch = _make_skill(
        tmp_path,
        name="argv-but-stdin",
        contract=contract,
        script="import sys\ndata = sys.stdin.read()\n",
    )
    assert "SS-R016" in findings_by_rule(json.loads(run_check(stdin_mismatch, "--format", "json").stdout))

    stdin_contract = (
        "invocation_contract:\n"
        "  version: 1\n"
        "  invocation: stdin\n"
        "  schema:\n"
        "    type: object\n"
        "    properties: {}\n"
        "    required: []\n"
        "    additionalProperties: false\n"
    )
    stdin_good = _make_skill(
        tmp_path,
        name="stdin-good",
        contract=stdin_contract,
        script="import json, sys\npayload = json.load(sys.stdin)\n",
    )
    assert "SS-R016" not in findings_by_rule(json.loads(run_check(stdin_good, "--format", "json").stdout))

    stdin_bad = _make_skill(
        tmp_path,
        name="stdin-but-argv",
        contract=stdin_contract,
        script=(
            "import argparse\n"
            "parser = argparse.ArgumentParser()\n"
            "parser.add_argument('--company-id')\n"
        ),
    )
    assert "SS-R016" in findings_by_rule(json.loads(run_check(stdin_bad, "--format", "json").stdout))

    missing_contract = _make_skill(tmp_path, name="missing-contract", script="print('{}')\n")
    text = (missing_contract / "SKILL.md").read_text(encoding="utf-8")
    (missing_contract / "SKILL.md").write_text(
        text.replace(
            text[text.index("invocation_contract:") : text.index("---\n# Demo")],
            "",
        ),
        encoding="utf-8",
    )
    missing_grouped = findings_by_rule(
        json.loads(run_check(missing_contract, "--format", "json").stdout)
    )
    assert "SS-R004" in missing_grouped
    assert "SS-R016" not in missing_grouped

    knowledge = tmp_path / "pure-knowledge"
    knowledge.mkdir()
    (knowledge / "muad.skill.json").write_text(
        json.dumps({"name": "pure-knowledge", "author": "tester", "platforms": []})
    )
    (knowledge / "SKILL.md").write_text("---\nname: pure-knowledge\n---\n# Guide\n")
    assert "SS-R016" not in findings_by_rule(
        json.loads(run_check(knowledge, "--format", "json").stdout)
    )


def test_ss_r017_warns_only_when_same_payload_is_written_and_printed(tmp_path: Path) -> None:
    target = _make_skill(
        tmp_path,
        name="double-output",
        script=(
            "import json, os\n"
            "def main():\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    payload = json.dumps({'rows': list(range(1000))})\n"
            "    with open(os.path.join(out, 'result.json'), 'w', encoding='utf-8') as handle:\n"
            "        handle.write(payload)\n"
            "    print(payload)\n"
        ),
    )
    findings = findings_by_rule(json.loads(run_check(target, "--format", "json").stdout))["SS-R017"]
    assert findings and findings[0]["severity"] == "warning"
    assert "bounded summary" in findings[0]["message"]

    benign = _make_skill(
        tmp_path,
        name="benign-output",
        script=(
            "import json, os\n"
            "def main():\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    with open(os.path.join(out, 'result.json'), 'w', encoding='utf-8') as handle:\n"
            "        json.dump({'status': 200}, handle)\n"
            "    print(json.dumps({'ok': True, 'status': 200}))\n"
        ),
    )
    assert "SS-R017" not in findings_by_rule(json.loads(run_check(benign, "--format", "json").stdout))


def test_ss_r018_warns_shared_state_overwrite_but_not_atomic_or_deliverable(tmp_path: Path) -> None:
    direct = _make_skill(
        tmp_path,
        name="direct-state",
        script=(
            "import os\n"
            "def save():\n"
            "    data_dir = os.environ['SKILL_DATA_DIR']\n"
            "    with open(os.path.join(data_dir, 'state.json'), 'w', encoding='utf-8') as handle:\n"
            "        handle.write('{}')\n"
        ),
    )
    findings = findings_by_rule(json.loads(run_check(direct, "--format", "json").stdout))["SS-R018"]
    assert findings and findings[0]["severity"] == "warning"
    assert "os.replace" in findings[0]["message"]

    atomic = _make_skill(
        tmp_path,
        name="atomic-state",
        script=(
            "import os\n"
            "def save():\n"
            "    data_dir = os.environ['SKILL_DATA_DIR']\n"
            "    temp = os.path.join(data_dir, '.state.tmp')\n"
            "    with open(temp, 'w', encoding='utf-8') as handle:\n"
            "        handle.write('{}')\n"
            "    os.replace(temp, os.path.join(data_dir, 'state.json'))\n"
        ),
    )
    assert "SS-R018" not in findings_by_rule(json.loads(run_check(atomic, "--format", "json").stdout))

    deliverable = _make_skill(
        tmp_path,
        name="deliverable-only",
        script=(
            "import os\n"
            "def main():\n"
            "    out = os.path.realpath(os.environ['SKILL_OUTPUT_DIR'])\n"
            "    with open(os.path.join(out, 'result.json'), 'w', encoding='utf-8') as handle:\n"
            "        handle.write('{}')\n"
        ),
    )
    assert "SS-R018" not in findings_by_rule(
        json.loads(run_check(deliverable, "--format", "json").stdout)
    )


def test_ss_r019_warns_instruction_size_line_without_changing_import_limit(tmp_path: Path) -> None:
    target = _make_skill(tmp_path, name="large-instructions")
    skill_md = target / "SKILL.md"
    base = skill_md.read_text(encoding="utf-8")
    prefix = (base + "中").encode()
    for offset in (-1, 0, 1):
        skill_md.write_bytes(prefix.ljust(64 * 1024 + offset, b"x"))
        rules = findings_by_rule(json.loads(run_check(target, "--format", "json").stdout))
        assert ("SS-R019" in rules) is (offset >= 0)
    skill_md.write_text(base + ("x" * (65 * 1024)) + "\n", encoding="utf-8")
    result = run_check(target, "--format", "json")
    assert result.returncode == 0, result.stderr
    findings = findings_by_rule(json.loads(result.stdout))["SS-R019"]
    assert findings and findings[0]["severity"] == "warning"
    assert "references/" in findings[0]["message"]

    small = _make_skill(tmp_path, name="small-instructions")
    assert "SS-R019" not in findings_by_rule(
        json.loads(run_check(small, "--format", "json").stdout)
    )


def test_ss_r020_warns_copy_or_duplicate_filename_into_output_dir(tmp_path: Path) -> None:
    copied = _make_skill(
        tmp_path,
        name="copied-output",
        script=(
            "import os, shutil\n"
            "def main():\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    shutil.copy2('build/report.html', os.path.join(out, 'report.html'))\n"
        ),
    )
    findings = findings_by_rule(json.loads(run_check(copied, "--format", "json").stdout))["SS-R020"]
    assert findings and findings[0]["severity"] == "warning"
    assert "SKILL_OUTPUT_DIR" in findings[0]["message"]

    duplicated = _make_skill(
        tmp_path,
        name="duplicated-output",
        script=(
            "import os\n"
            "def main():\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    with open(os.path.join('build', 'report.html'), 'w', encoding='utf-8') as handle:\n"
            "        handle.write('x')\n"
            "    with open(os.path.join(out, 'report.html'), 'w', encoding='utf-8') as handle:\n"
            "        handle.write('x')\n"
        ),
    )
    assert "SS-R020" in findings_by_rule(
        json.loads(run_check(duplicated, "--format", "json").stdout)
    )

    direct = _make_skill(
        tmp_path,
        name="direct-output",
        script=(
            "import os\n"
            "def main():\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    with open(os.path.join(out, 'report.html'), 'w', encoding='utf-8') as handle:\n"
            "        handle.write('x')\n"
        ),
    )
    assert "SS-R020" not in findings_by_rule(
        json.loads(run_check(direct, "--format", "json").stdout)
    )


def test_new_rule_findings_are_stable_and_report_category(tmp_path: Path) -> None:
    target = _make_skill(
        tmp_path,
        name="stable-warning",
        script=(
            "import json, os\n"
            "def main():\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    payload = json.dumps({'rows': list(range(1000))})\n"
            "    with open(os.path.join(out, 'result.json'), 'w', encoding='utf-8') as handle:\n"
            "        handle.write(payload)\n"
            "    print(payload)\n"
        ),
    )
    first = run_check(target, "--format", "json")
    second = run_check(target, "--format", "json")
    first_data = json.loads(first.stdout)
    second_data = json.loads(second.stdout)
    assert first_data == second_data
    assert first_data["summary"]["fingerprint"] == second_data["summary"]["fingerprint"]
    markdown = run_check(target, "--format", "markdown")
    assert markdown.returncode == 0
    assert "SS-R017" in markdown.stdout
    rules = (SKILL_ROOT / "references" / "rules.md").read_text(encoding="utf-8")
    assert "SS-R017" in rules


def test_ss_r015_and_r009_cover_status_if_failure_branches(tmp_path: Path) -> None:
    bad = _make_skill(
        tmp_path,
        name="status-if-bad",
        script=(
            "import json, sys\n"
            "def main():\n"
            "    status = 500\n"
            "    if status >= 400:\n"
            "        print(json.dumps({'ok': False}), file=sys.stderr)\n"
            "        sys.exit(1)\n"
        ),
    )
    findings = findings_by_rule(json.loads(run_check(bad, "--format", "json").stdout))
    assert any(item["severity"] == "error" for item in findings["SS-R015"])

    good = _make_skill(
        tmp_path,
        name="status-if-good",
        script=(
            "import json, sys\n"
            "def main():\n"
            "    status = 500\n"
            "    if status >= 400:\n"
            "        payload = {'ok': False, 'error': {'code': 'PLATFORM_BUSINESS_ERROR', "
            "'message': 'upstream failed', 'retryable': False}}\n"
            "        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)\n"
            "        sys.exit(1)\n"
        ),
    )
    assert findings_by_rule(json.loads(run_check(good, "--format", "json").stdout)).get("SS-R015") is None

    stdout = _make_skill(
        tmp_path,
        name="status-if-stdout",
        script=(
            "import sys\n"
            "def main():\n"
            "    status = 500\n"
            "    if status >= 400:\n"
            "        print('failed')\n"
            "        sys.exit(1)\n"
        ),
    )
    stdout_findings = findings_by_rule(json.loads(run_check(stdout, "--format", "json").stdout))
    assert stdout_findings["SS-R009"] and stdout_findings["SS-R015"]


def test_path_write_text_and_module_level_data_dir_are_detected(tmp_path: Path) -> None:
    plain = _make_skill(
        tmp_path,
        name="path-write-no-env",
        script=(
            "from pathlib import Path\n"
            "def main():\n"
            "    Path('report.txt').write_text('x')\n"
        ),
    )
    assert "SS-R010" in findings_by_rule(json.loads(run_check(plain, "--format", "json").stdout))

    double = _make_skill(
        tmp_path,
        name="path-write-double",
        script=(
            "import json, os\n"
            "from pathlib import Path\n"
            "def main():\n"
            "    out = Path(os.environ['SKILL_OUTPUT_DIR'])\n"
            "    payload = json.dumps({'rows': list(range(100))})\n"
            "    Path(out, 'result.json').write_text(payload)\n"
            "    print(payload)\n"
        ),
    )
    assert "SS-R017" in findings_by_rule(json.loads(run_check(double, "--format", "json").stdout))

    shared = _make_skill(
        tmp_path,
        name="module-data-write",
        script=(
            "import os\n"
            "from pathlib import Path\n"
            "data_dir = os.environ['SKILL_DATA_DIR']\n"
            "def save():\n"
            "    Path(data_dir, 'state.json').write_text('{}')\n"
        ),
    )
    assert "SS-R018" in findings_by_rule(json.loads(run_check(shared, "--format", "json").stdout))

    duplicate = _make_skill(
        tmp_path,
        name="path-duplicate-write",
        script=(
            "import os\n"
            "from pathlib import Path\n"
            "def main():\n"
            "    out = Path(os.environ['SKILL_OUTPUT_DIR'])\n"
            "    Path('build', 'report.html').write_text('x')\n"
            "    Path(out, 'report.html').write_text('x')\n"
        ),
    )
    assert "SS-R020" in findings_by_rule(json.loads(run_check(duplicate, "--format", "json").stdout))

    direct = _make_skill(
        tmp_path,
        name="path-direct-write",
        script=(
            "import os\n"
            "from pathlib import Path\n"
            "def main():\n"
            "    out = Path(os.environ['SKILL_OUTPUT_DIR'])\n"
            "    Path(out, 'report.html').write_text('x')\n"
        ),
    )
    assert "SS-R020" not in findings_by_rule(json.loads(run_check(direct, "--format", "json").stdout))


def test_ss_r009_flags_bare_exit_and_valid_envelope_without_nonzero_exit(tmp_path: Path) -> None:
    bare = _make_skill(
        tmp_path,
        name="bare-exit",
        script=(
            "import sys\n"
            "def main():\n"
            "    try:\n        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        print('failed', file=sys.stderr)\n"
            "        exit()\n"
        ),
    )
    findings = findings_by_rule(json.loads(run_check(bare, "--format", "json").stdout))
    assert any("exits 0" in item["message"] for item in findings["SS-R009"])

    bare_system_exit = _make_skill(
        tmp_path,
        name="bare-system-exit",
        script=(
            "def main():\n"
            "    try:\n        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        raise SystemExit()\n"
        ),
    )
    findings = findings_by_rule(
        json.loads(run_check(bare_system_exit, "--format", "json").stdout)
    )
    assert any("SystemExit(0)" in item["message"] for item in findings["SS-R009"])

    no_exit = _make_skill(
        tmp_path,
        name="valid-envelope-no-exit",
        script=(
            "import json, sys\n"
            "def main():\n"
            "    try:\n        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        payload = {'ok': False, 'error': {'code': 'X', 'message': 'bad', "
            "'retryable': False}}\n"
            "        print(json.dumps(payload), file=sys.stderr)\n"
        ),
    )
    findings = findings_by_rule(json.loads(run_check(no_exit, "--format", "json").stdout))
    assert any("does not exit non-zero" in item["message"] for item in findings["SS-R009"])


def test_ss_r015_ignores_3xx_redirect_branches_and_checks_else_branches(tmp_path: Path) -> None:
    redirect = _make_skill(
        tmp_path,
        name="redirect-branch",
        script=(
            "import sys\n"
            "def main():\n"
            "    status = 302\n"
            "    if status >= 300:\n"
            "        print('redirect', file=sys.stderr)\n"
            "        sys.exit(1)\n"
        ),
    )
    findings = findings_by_rule(json.loads(run_check(redirect, "--format", "json").stdout))
    assert "SS-R015" not in findings

    else_bad = _make_skill(
        tmp_path,
        name="else-bad",
        script=(
            "import sys\n"
            "def main():\n"
            "    status = 500\n"
            "    if status < 400:\n"
            "        print('ok')\n"
            "    else:\n"
            "        print('failed', file=sys.stderr)\n"
            "        sys.exit(1)\n"
        ),
    )
    findings = findings_by_rule(json.loads(run_check(else_bad, "--format", "json").stdout))
    assert any(item["severity"] == "error" for item in findings["SS-R015"])

    else_good = _make_skill(
        tmp_path,
        name="else-good",
        script=(
            "import json, sys\n"
            "def main():\n"
            "    status = 500\n"
            "    if status < 400:\n"
            "        print('ok')\n"
            "    else:\n"
            "        payload = {'ok': False, 'error': {'code': 'X', 'message': 'bad', "
            "'retryable': False}}\n"
            "        print(json.dumps(payload), file=sys.stderr)\n"
            "        sys.exit(1)\n"
        ),
    )
    assert "SS-R015" not in findings_by_rule(
        json.loads(run_check(else_good, "--format", "json").stdout)
    )


def test_ss_r015_requires_message_and_retryable_and_uses_last_stderr_output(
    tmp_path: Path,
) -> None:
    missing_fields = _make_skill(
        tmp_path,
        name="missing-fields",
        script=(
            "import json, sys\n"
            "def main():\n"
            "    try:\n        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        print(json.dumps({'ok': False, 'error': {'code': 'X'}}), "
            "file=sys.stderr)\n"
            "        sys.exit(1)\n"
        ),
    )
    findings = findings_by_rule(
        json.loads(run_check(missing_fields, "--format", "json").stdout)
    )
    assert any("message" in item["message"] for item in findings["SS-R015"])

    debug_then_helper = _make_skill(
        tmp_path,
        name="debug-then-helper",
        script=(
            "import json, sys\n"
            "def _emit_error():\n"
            "    payload = {'ok': False, 'error': {'code': 'X', 'message': 'bad', "
            "'retryable': False}}\n"
            "    print(json.dumps(payload), file=sys.stderr)\n"
            "def main():\n"
            "    try:\n        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        print('debug context', file=sys.stderr)\n"
            "        _emit_error()\n"
            "        sys.exit(1)\n"
        ),
    )
    assert "SS-R015" not in findings_by_rule(
        json.loads(run_check(debug_then_helper, "--format", "json").stdout)
    )

    helper_valid_then_invalid = _make_skill(
        tmp_path,
        name="helper-valid-then-invalid",
        script=(
            "import json, sys\n"
            "def _emit_error():\n"
            "    print(json.dumps({'ok': False, 'error': {'code': 'X', 'message': 'bad', "
            "'retryable': False}}), file=sys.stderr)\n"
            "    print(json.dumps({'ok': False}), file=sys.stderr)\n"
            "def main():\n"
            "    try:\n        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        _emit_error()\n"
            "        sys.exit(1)\n"
        ),
    )
    findings = findings_by_rule(
        json.loads(run_check(helper_valid_then_invalid, "--format", "json").stdout)
    )
    assert any(item["severity"] == "error" for item in findings["SS-R015"])


def test_business_exception_wrapping_leaves_envelope_to_caller(tmp_path: Path) -> None:
    target = _make_skill(tmp_path, script="""def parse(text):
    try:
        return int(text)
    except ValueError as exc:
        raise RuntimeError("invalid input") from exc
""")
    assert "SS-R015" not in findings_by_rule(json.loads(run_check(target, "--format", "json").stdout))


def test_recursive_last_stderr_is_uncertain_but_preserves_exit_facts(tmp_path: Path) -> None:
    script = """import json, sys
def a(n):
    print("not ready", file=sys.stderr)
    if n: b(n - 1)
def b(n):
    print(json.dumps({"ok": False, "error": {
        "code": "FAIL", "message": "retry", "retryable": True}}), file=sys.stderr)
    if n: c(n - 1)
def c(n):
    if n: a(n - 1)
    sys.exit(1)
def main():
    try:
        work()
    except Exception:
        a(3)
"""
    target = _make_skill(tmp_path, name="recursive", script=script)
    findings = findings_by_rule(json.loads(run_check(target, "--format", "json").stdout))
    assert "SS-R009" not in findings
    assert [item["severity"] for item in findings["SS-R015"]] == ["warning"]

    # A later, unconditional write decides the last stderr line even across a cycle.
    direct = script.replace("if n: b(n - 1)", "if n: b(n - 1)\n    print('bad', file=sys.stderr)")
    target = _make_skill(tmp_path, name="direct", script=direct)
    findings = findings_by_rule(json.loads(run_check(target, "--format", "json").stdout))
    assert [item["severity"] for item in findings["SS-R015"]] == ["error"]


def test_ss_r009_and_r015_resolve_helper_termination_and_transitive_envelopes(
    tmp_path: Path,
) -> None:
    wrapped = _make_skill(
        tmp_path,
        name="helper-wrapped-envelope",
        script=(
            "import json, sys\n"
            "def _emit_error(code, message):\n"
            "    payload = {'ok': False, 'error': {'code': code, 'message': message, "
            "'retryable': False}}\n"
            "    print(json.dumps(payload), file=sys.stderr)\n"
            "    sys.exit(1)\n"
            "def _fail():\n"
            "    _emit_error('X', 'bad')\n"
            "def main():\n"
            "    try:\n"
            "        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        _fail()\n"
        ),
    )
    findings = findings_by_rule(json.loads(run_check(wrapped, "--format", "json").stdout))
    assert "SS-R015" not in findings
    assert "SS-R009" not in findings

    stdout_helper = _make_skill(
        tmp_path,
        name="helper-stdout",
        script=(
            "import sys\n"
            "def _fail():\n"
            "    print('failed')\n"
            "    sys.exit(1)\n"
            "def main():\n"
            "    try:\n"
            "        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        _fail()\n"
        ),
    )
    assert "SS-R009" in findings_by_rule(
        json.loads(run_check(stdout_helper, "--format", "json").stdout)
    )

    zero_helper = _make_skill(
        tmp_path,
        name="helper-exit-zero",
        script=(
            "import sys\n"
            "def _stop():\n"
            "    sys.exit(0)\n"
            "def main():\n"
            "    try:\n"
            "        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        _stop()\n"
        ),
    )
    assert "SS-R009" in findings_by_rule(
        json.loads(run_check(zero_helper, "--format", "json").stdout)
    )

    bare_raise = _make_skill(
        tmp_path,
        name="bare-reraise",
        script=(
            "def _cleanup():\n"
            "    return None\n"
            "def main():\n"
            "    try:\n"
            "        raise RuntimeError('x')\n"
            "    except Exception:\n"
            "        _cleanup()\n"
            "        raise\n"
        ),
    )
    assert "SS-R009" not in findings_by_rule(
        json.loads(run_check(bare_raise, "--format", "json").stdout)
    )

    branch_raise = _make_skill(
        tmp_path,
        name="branch-reraise",
        script=(
            "def main():\n"
            "    status = 500\n"
            "    if status >= 400:\n"
            "        raise\n"
        ),
    )
    assert "SS-R009" not in findings_by_rule(
        json.loads(run_check(branch_raise, "--format", "json").stdout)
    )


def test_ss_r017_ignores_nested_scope_same_name_and_catches_stdout_write(
    tmp_path: Path,
) -> None:
    nested = _make_skill(
        tmp_path,
        name="nested-payload",
        script=(
            "import json, os\n"
            "def _save(payload):\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    with open(os.path.join(out, 'result.json'), 'w', encoding='utf-8') as handle:\n"
            "        handle.write(payload)\n"
            "def main():\n"
            "    payload = json.dumps({'summary': 'small'})\n"
            "    _save(json.dumps({'rows': list(range(1000))}))\n"
            "    print(payload)\n"
        ),
    )
    assert "SS-R017" not in findings_by_rule(
        json.loads(run_check(nested, "--format", "json").stdout)
    )

    direct = _make_skill(
        tmp_path,
        name="stdout-write-payload",
        script=(
            "import json, os, sys\n"
            "def main():\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    payload = json.dumps({'rows': list(range(1000))})\n"
            "    with open(os.path.join(out, 'result.json'), 'w', encoding='utf-8') as handle:\n"
            "        handle.write(payload)\n"
            "    sys.stdout.write(payload)\n"
        ),
    )
    assert "SS-R017" in findings_by_rule(
        json.loads(run_check(direct, "--format", "json").stdout)
    )


def test_ss_r018_excludes_output_and_append_logs_but_warns_shared_state(
    tmp_path: Path,
) -> None:
    mixed = _make_skill(
        tmp_path,
        name="mixed-state-output",
        script=(
            "import os\n"
            "from pathlib import Path\n"
            "def main():\n"
            "    data_dir = Path(os.environ['SKILL_DATA_DIR'])\n"
            "    out_dir = Path(os.environ['SKILL_OUTPUT_DIR'])\n"
            "    state = (data_dir / 'state.json').read_text(encoding='utf-8')\n"
            "    report = out_dir / 'report.json'\n"
            "    report.write_text(state, encoding='utf-8')\n"
        ),
    )
    assert "SS-R018" not in findings_by_rule(
        json.loads(run_check(mixed, "--format", "json").stdout)
    )

    appending = _make_skill(
        tmp_path,
        name="append-log",
        script=(
            "import os\n"
            "def main():\n"
            "    data_dir = os.environ['SKILL_DATA_DIR']\n"
            "    with open(os.path.join(data_dir, 'events.log'), 'a', encoding='utf-8') as handle:\n"
            "        handle.write('event\\n')\n"
        ),
    )
    assert "SS-R018" not in findings_by_rule(
        json.loads(run_check(appending, "--format", "json").stdout)
    )

    module_output = _make_skill(
        tmp_path,
        name="module-output-var",
        script=(
            "import os\n"
            "from pathlib import Path\n"
            "data_dir = Path(os.environ['SKILL_DATA_DIR'])\n"
            "out_dir = Path(os.environ['SKILL_OUTPUT_DIR'])\n"
            "def main():\n"
            "    state = (data_dir / 'state.json').read_text(encoding='utf-8')\n"
            "    (out_dir / 'report.txt').write_text(state, encoding='utf-8')\n"
        ),
    )
    assert "SS-R018" not in findings_by_rule(
        json.loads(run_check(module_output, "--format", "json").stdout)
    )


def test_ss_r020_resolves_assigned_and_keyword_destinations_with_exemptions(
    tmp_path: Path,
) -> None:
    assigned = _make_skill(
        tmp_path,
        name="assigned-dest",
        script=(
            "import os, shutil\n"
            "def main():\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    dest = os.path.join(out, 'report.html')\n"
            "    shutil.copy2('build/report.html', dest)\n"
        ),
    )
    assert "SS-R020" in findings_by_rule(
        json.loads(run_check(assigned, "--format", "json").stdout)
    )

    keyword = _make_skill(
        tmp_path,
        name="keyword-dest",
        script=(
            "import os, shutil\n"
            "def main():\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    dest = os.path.join(out, 'report.html')\n"
            "    shutil.copy2('build/report.html', dst=dest)\n"
        ),
    )
    assert "SS-R020" in findings_by_rule(
        json.loads(run_check(keyword, "--format", "json").stdout)
    )

    converting = _make_skill(
        tmp_path,
        name="format-conversion",
        script=(
            "import os, shutil\n"
            "def main():\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    shutil.copy2('build/report.png', os.path.join(out, 'report.pdf'))\n"
        ),
    )
    assert "SS-R020" not in findings_by_rule(
        json.loads(run_check(converting, "--format", "json").stdout)
    )

    staging = _make_skill(
        tmp_path,
        name="staging-move",
        script=(
            "import os, shutil\n"
            "def main():\n"
            "    out = os.environ['SKILL_OUTPUT_DIR']\n"
            "    shutil.move('tmp/report.html', os.path.join(out, 'report.html'))\n"
        ),
    )
    assert "SS-R020" not in findings_by_rule(
        json.loads(run_check(staging, "--format", "json").stdout)
    )



def test_ss_r009_and_r015_allow_degradation_diagnostics_but_flag_envelope_attempts(
    tmp_path: Path,
) -> None:
    degraded = _make_skill(
        tmp_path,
        name="degraded-diagnostic",
        script=(
            "import sys\n"
            "def main():\n"
            "    stats = {}\n"
            "    try:\n"
            "        raise RuntimeError('stats unavailable')\n"
            "    except RuntimeError as exc:\n"
            "        print(f'stats degraded: {exc}', file=sys.stderr)\n"
            "        stats = {}\n"
            "    print('{}')\n"
            "    return 0\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main())\n"
        ),
    )
    findings = findings_by_rule(json.loads(run_check(degraded, "--format", "json").stdout))
    assert "SS-R009" not in findings
    assert "SS-R015" not in findings

    status_degraded = _make_skill(
        tmp_path,
        name="status-degraded-diagnostic",
        script=(
            "import sys\n"
            "def main():\n"
            "    status = 502\n"
            "    payload = {}\n"
            "    if status >= 400:\n"
            "        print('upstream degraded, continue with empty rows', file=sys.stderr)\n"
            "        payload = {'rows': []}\n"
            "    print('{}')\n"
            "    return 0\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main())\n"
        ),
    )
    branch_findings = findings_by_rule(
        json.loads(run_check(status_degraded, "--format", "json").stdout)
    )
    assert "SS-R009" not in branch_findings
    assert "SS-R015" not in branch_findings

    dynamic = _make_skill(
        tmp_path,
        name="nonterminal-dynamic-stderr",
        script=(
            "import sys\n"
            "def main():\n"
            "    try:\n"
            "        raise RuntimeError('maybe')\n"
            "    except Exception as exc:\n"
            "        print(build_payload(exc), file=sys.stderr)\n"
            "    return 0\n"
            "def build_payload(exc):\n"
            "    return {'ok': False, 'error': {'code': 'X', 'message': str(exc), 'retryable': False}}\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main())\n"
        ),
    )
    dynamic_findings = findings_by_rule(
        json.loads(run_check(dynamic, "--format", "json").stdout)
    ).get("SS-R015", [])
    assert dynamic_findings and all(item["severity"] == "warning" for item in dynamic_findings)
    assert "SS-R009" not in findings_by_rule(
        json.loads(run_check(dynamic, "--format", "json").stdout)
    )



def test_ss_r009_and_r015_parse_static_json_stderr_by_value_and_exit_behavior(
    tmp_path: Path,
) -> None:
    ok_diagnostic = _make_skill(
        tmp_path,
        name="json-ok-diagnostic",
        script=(
            "import json, sys\n"
            "def main():\n"
            "    try:\n"
            "        raise RuntimeError('cache miss')\n"
            "    except RuntimeError:\n"
            "        print(json.dumps({'ok': True, 'note': 'cache miss'}), file=sys.stderr)\n"
            "    print('{}')\n"
            "    return 0\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main())\n"
        ),
    )
    ok_findings = findings_by_rule(
        json.loads(run_check(ok_diagnostic, "--format", "json").stdout)
    )
    assert "SS-R009" not in ok_findings and "SS-R015" not in ok_findings

    scalar_error_diagnostic = _make_skill(
        tmp_path,
        name="json-scalar-error-diagnostic",
        script=(
            "import json, sys\n"
            "def main():\n"
            "    try:\n"
            "        raise RuntimeError('upstream slow')\n"
            "    except RuntimeError:\n"
            "        print(json.dumps({'error': 'upstream slow', 'level': 'warning'}), "
            "file=sys.stderr)\n"
            "    print('{}')\n"
            "    return 0\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main())\n"
        ),
    )
    diag_findings = findings_by_rule(
        json.loads(run_check(scalar_error_diagnostic, "--format", "json").stdout)
    )
    assert "SS-R009" not in diag_findings and "SS-R015" not in diag_findings

    envelope_text = (
        '{"ok": false, "error": {"code": "X", "message": "bad", "retryable": false}}'
    )
    valid_envelope_return_zero = _make_skill(
        tmp_path,
        name="json-literal-envelope-zero",
        script=(
            "import sys\n"
            "def main():\n"
            "    try:\n"
            "        raise RuntimeError('bad')\n"
            "    except RuntimeError:\n"
            f"        print({envelope_text!r}, file=sys.stderr)\n"
            "        return 0\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main())\n"
        ),
    )
    zero_findings = findings_by_rule(
        json.loads(run_check(valid_envelope_return_zero, "--format", "json").stdout)
    )
    assert "SS-R015" not in zero_findings
    assert any(item["severity"] == "error" for item in zero_findings["SS-R009"])

    valid_envelope_return_one = _make_skill(
        tmp_path,
        name="json-literal-envelope-one",
        script=(
            "import sys\n"
            "def main():\n"
            "    try:\n"
            "        raise RuntimeError('bad')\n"
            "    except RuntimeError:\n"
            f"        print({envelope_text!r}, file=sys.stderr)\n"
            "        return 1\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main())\n"
        ),
    )
    one_findings = findings_by_rule(
        json.loads(run_check(valid_envelope_return_one, "--format", "json").stdout)
    )
    assert "SS-R015" not in one_findings and "SS-R009" not in one_findings
