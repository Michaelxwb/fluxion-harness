"""TASK-001: real small-sample delivery baseline and strict compare semantics.

Real boundaries: real PostgreSQL (isolated clone), real Worker/Runtime delivery loops, real
HTTP over a loopback listener with request counters, and real DB statement counters. The full
matrix runs outside the declared tests; this file proves the same entry point works and that
`compare` rejects regressions, missing samples, false sends and unverifiable evidence.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from agent_worker.conftest import TenantContext

from scripts.benchmark_delivery import (
    DEFAULT_THRESHOLDS,
    compare_reports,
    main,
    run_small_benchmark,
)

pytestmark = pytest.mark.integration


async def test_small_baseline_runs_real_delivery_paths(tenant: TenantContext) -> None:
    scenarios = (
        "webchat_inbox",
        "outbox_success",
        "outbox_retry",
        "runtime_pump",
    )
    report = await run_small_benchmark(
        session_factory=tenant.session_factory,
        tenant_id=tenant.tenant_id,
        settings=tenant.settings,
        scenarios=scenarios,
        repeats=1,
        label="baseline",
        thresholds={**DEFAULT_THRESHOLDS, "min_samples": 1},
    )

    assert report["schema"] == 1
    assert report["label"] == "baseline"
    assert report["build"]["head"]
    assert report["config_fingerprint"]
    for scenario in scenarios:
        data = report["scenarios"][scenario]
        correctness = data["correctness"]
        assert correctness["planned"] == correctness["received"], scenario
        assert correctness["duplicates"] == 0, scenario
        assert correctness["missing"] == 0, scenario
        assert data["summary"]["metrics_complete"] is True, scenario
        sample = data["samples"][0]
        assert sample["sql_statements"] > 0, scenario
        assert sample["http_requests"] > 0, scenario
        assert sample["terminal_status"] in {"SENT", "APPLIED", "DELIVERED"}, scenario
        assert sample["failure"] == "", scenario

    retry = report["scenarios"]["outbox_retry"]["samples"][0]
    assert retry["http_requests"] == 2, "retry must be a second real HTTP attempt"
    assert retry["duplicates"] == 0, "a retry is not a duplicate send"


def _sample(
    latency: float = 10.0,
    *,
    planned: int = 1,
    received: int = 1,
    duplicates: int = 0,
    missing: int = 0,
    complete: bool = True,
) -> dict[str, Any]:
    return {
        "latency_ms": latency,
        "queue_wait_ms": 0.0,
        "sql_statements": 3,
        "sql_transactions": 1,
        "http_requests": received,
        "planned": planned,
        "received": received,
        "duplicates": duplicates,
        "missing": missing,
        "unknown": 0,
        "terminal_status": "SENT",
        "metrics_complete": complete,
        "cpu_ms": 0.0,
        "max_rss_kb": 0,
        "failure": "",
    }


def _report(
    scenarios: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    label: str = "baseline",
    fingerprint: str = "same",
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for name, samples in scenarios.items():
        payload[name] = {
            "samples": list(samples),
            "correctness": {
                "planned": sum(int(sample["planned"]) for sample in samples),
                "received": sum(int(sample["received"]) for sample in samples),
                "duplicates": sum(int(sample["duplicates"]) for sample in samples),
                "missing": sum(int(sample["missing"]) for sample in samples),
                "unknown": sum(int(sample["unknown"]) for sample in samples),
            },
            "summary": {"metrics_complete": all(bool(sample["metrics_complete"]) for sample in samples)},
        }
    return {
        "schema": 1,
        "label": label,
        "config_fingerprint": fingerprint,
        "thresholds": {**DEFAULT_THRESHOLDS, "min_samples": 2},
        "scenarios": payload,
    }


def test_compare_accepts_same_samples() -> None:
    samples = [_sample(10.0), _sample(11.0)]
    baseline = _report({"text_success": samples})
    candidate = _report({"text_success": [_sample(10.5), _sample(11.2)]}, label="candidate")

    assert compare_reports(baseline, candidate) == []


def test_compare_rejects_missing_scenario_and_samples() -> None:
    baseline = _report({"text_success": [_sample(10.0), _sample(11.0)]})
    candidate = _report({"outbox_success": [_sample(10.0), _sample(11.0)]}, label="candidate")
    failures = compare_reports(baseline, candidate)
    assert any("missing candidate scenarios" in item for item in failures), failures
    assert any("unexpected candidate scenarios" in item for item in failures), failures

    one_sample = _report({"text_success": [_sample(10.0)]}, label="candidate")
    failures = compare_reports(baseline, one_sample)
    assert any("insufficient samples" in item for item in failures), failures


def test_compare_rejects_regression_and_variation() -> None:
    baseline = _report({"text_success": [_sample(10.0), _sample(10.0)]})
    candidate = _report(
        {"text_success": [_sample(20.0), _sample(20.0)]},
        label="candidate",
    )
    failures = compare_reports(baseline, candidate)
    assert any("p95 regression" in item for item in failures), failures

    variable = _report(
        {"text_success": [_sample(1.0), _sample(100.0)]},
        label="candidate",
    )
    failures = compare_reports(baseline, variable)
    assert any("variation" in item for item in failures), failures


def test_compare_rejects_false_send_and_unverifiable() -> None:
    baseline = _report({"text_success": [_sample(10.0), _sample(10.0)]})
    duplicate = _report(
        {
            "text_success": [
                _sample(10.0, received=2, duplicates=1),
                _sample(10.0, received=2, duplicates=1),
            ]
        },
        label="candidate",
    )
    failures = compare_reports(baseline, duplicate)
    assert any("correctness mismatch" in item for item in failures), failures

    unverifiable = _report(
        {
            "text_success": [
                _sample(10.0, complete=False),
                _sample(10.0, complete=False),
            ]
        },
        label="candidate",
    )
    failures = compare_reports(baseline, unverifiable)
    assert any("metrics incomplete" in item for item in failures), failures


def test_compare_rejects_fingerprint_mismatch() -> None:
    baseline = _report({"text_success": [_sample(10.0), _sample(10.0)]})
    candidate = _report(
        {"text_success": [_sample(10.0), _sample(10.0)]},
        label="candidate",
        fingerprint="other",
    )
    failures = compare_reports(baseline, candidate)
    assert any("fingerprint mismatch" in item for item in failures), failures


def test_compare_cli_returns_nonzero_for_guard_cases(tmp_path: Path) -> None:
    baseline = _report({"text_success": [_sample(10.0), _sample(10.0)]})
    equal = _report({"text_success": [_sample(10.0), _sample(10.0)]}, label="candidate")
    regression = _report({"text_success": [_sample(20.0), _sample(20.0)]}, label="candidate")
    missing = _report({"outbox_success": [_sample(10.0), _sample(10.0)]}, label="candidate")
    false_send = _report(
        {
            "text_success": [
                _sample(10.0, received=2, duplicates=1),
                _sample(10.0, received=2, duplicates=1),
            ]
        },
        label="candidate",
    )
    incomplete = _report(
        {"text_success": [_sample(10.0, complete=False), _sample(10.0, complete=False)]},
        label="candidate",
    )
    insufficient = _report({"text_success": [_sample(10.0)]}, label="candidate")

    for name, candidate in {
        "regression": regression,
        "missing": missing,
        "false_send": false_send,
        "incomplete": incomplete,
        "insufficient": insufficient,
    }.items():
        directory = tmp_path / name
        directory.mkdir()
        (directory / "baseline.json").write_text(json.dumps(baseline), encoding="utf-8")
        (directory / "candidate.json").write_text(json.dumps(candidate), encoding="utf-8")
        assert main(["compare", "--output", str(directory)]) != 0, name

    equal_dir = tmp_path / "equal"
    equal_dir.mkdir()
    (equal_dir / "baseline.json").write_text(json.dumps(baseline), encoding="utf-8")
    (equal_dir / "candidate.json").write_text(json.dumps(equal), encoding="utf-8")
    assert main(["compare", "--output", str(equal_dir)]) == 0

    missing_file = tmp_path / "missing_file"
    missing_file.mkdir()
    assert main(["compare", "--output", str(missing_file)]) != 0
