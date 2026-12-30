"""E-03: diagnostic fields stay raw while credential-shaped fields are masked."""

from __future__ import annotations

import io
import json
import zipfile
from uuid import uuid4

from muad_console_platform.application.execution_diagnosis import build_diagnosis
from muad_console_platform.application.execution_export_render import (
    mask_credentials,
    render_json,
    render_zip,
)
from muad_console_platform.application.execution_export_view import build_report

from tests.console_platform.test_execution_diagnosis import _run_bundle


def test_history_exports_preserve_nested_diagnostic_lines_without_credentials() -> None:
    marker = uuid4().hex
    diagnostic = {"api_key": marker, "region": '华南 "A"', "input_tokens": 321}
    lines = [json.dumps({"diagnostic": json.dumps(diagnostic)}), '{"ok": false}']
    preview = json.dumps({"stderr": "\n".join(lines), "exit_code": 1})
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))
    report["timeline"][-1]["payload"]["preview"] = preview

    raw = render_json(report)
    with zipfile.ZipFile(io.BytesIO(render_zip(report))) as archive:
        assert all(marker.encode() not in archive.read(name) for name in archive.namelist())
        assert json.loads(archive.read("report.json")) == json.loads(raw)
    assert marker.encode() not in raw
    safe = json.loads(raw)["timeline"][-1]["payload"]["preview"]
    first, second = json.loads(safe)["stderr"].splitlines()
    assert json.loads(json.loads(first)["diagnostic"]) == {**diagnostic, "api_key": "***"}
    assert json.loads(second) == {"ok": False}


def test_e03_zip_masks_secrets_but_keeps_diagnostics() -> None:
    bundle = _run_bundle(status="FAILED", error_code="RUN_NO_PROGRESS")
    report = build_report(bundle, build_diagnosis(bundle))
    archive_bytes = render_zip(report)

    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        content = {name: archive.read(name).decode("utf-8") for name in archive.namelist()}

    combined = "\n".join(content.values())
    assert "sk-should-be-masked" not in combined
    assert "工具失败诊断-原文" in content["report.json"]
    assert "skill failed diagnostic-原文" in content["report.json"]
    assert json.loads(content["report.json"])["data_policy"] == {
        "diagnostic_fields": "raw",
        "credentials": "masked",
        "conversation_text": "included",
        "admin_only": True,
    }


def test_e03_masking_does_not_touch_token_counts() -> None:
    masked = mask_credentials(
        {
            "input_tokens": 100,
            "output_tokens": 20,
            "max_tokens": 4096,
            "history_budget_tokens": 251904,
            "api_key": "sk-live",
            "Authorization": "Bearer token-value-123",
        }
    )
    assert masked["input_tokens"] == 100
    assert masked["output_tokens"] == 20
    assert masked["max_tokens"] == 4096
    assert masked["history_budget_tokens"] == 251904
    assert "sk-live" not in json.dumps(masked)
    assert "token-value-123" not in json.dumps(masked)


def test_e03_history_budget_tokens_is_verifiable_in_json_and_markdown() -> None:
    bundle = _run_bundle(status="COMPLETED", error_code=None)
    section = bundle.sections["runtime.canonical_event"]
    sections = dict(bundle.sections)
    sections["runtime.runtime_snapshot"] = type(section)(
        status="ok",
        rows=(
            {
                "policy_json": {
                    "compaction": {
                        "history_budget_tokens": 251904,
                        "tool_result": {"persist_threshold_bytes": 32768},
                        "summary": {"enabled": True},
                    }
                }
            },
        ),
    )
    bundle = type(bundle)(
        kind=bundle.kind,
        record=bundle.record,
        sections=sections,
        truncation=bundle.truncation,
        database_snapshot=bundle.database_snapshot,
    )
    report = build_report(bundle, build_diagnosis(bundle))
    archive_bytes = render_zip(report)
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        payload = json.loads(archive.read("report.json"))
        markdown = archive.read("report.md").decode("utf-8")
    assert payload["execution"]["snapshot"]["effective_budget"]["history_budget_tokens"] == 251904
    assert payload["execution"]["snapshot"]["effective_budget"]["persist_threshold_bytes"] == 32768
    assert "history_budget_tokens=251904" in markdown
    assert "history_budget_tokens=***" not in markdown


def test_e03_masking_covers_quoted_json_cookie_pem_credentials() -> None:
    masked = mask_credentials(
        {
            "evidence_preview": 'KeyError: "access_token":"DUMMY_A"',
            "error_message": (
                "Cookie: first=SECRET1; second=SECRET2\n"
                "-----BEGIN PRIVATE KEY-----\nPEM_BODY\n-----END PRIVATE KEY-----"
            ),
            "safe": "visible",
            "input_tokens": 10,
        }
    )
    rendered = json.dumps(masked)
    for secret in ("DUMMY_A", "SECRET1", "SECRET2", "PEM_BODY"):
        assert secret not in rendered
    assert masked["safe"] == "visible"
    assert masked["input_tokens"] == 10
