"""TASK-019 FEAT-21: long-IO Skill profile contract, report schema and regression guards.

The real-stack run is exercised by `scripts/capacity/long_io_skill_profile.py`
(local baseline in `scripts/capacity/LONG_IO_PROFILE_BASELINE.md`). These tests lock
the profile/report contracts and reject the forbidden "fake optimization" shapes on
the real repository sources, with counterexamples proving each guard fails closed.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.unit


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


profile_module = _load_module(
    "capacity_long_io_skill_profile_script",
    ROOT / "scripts/capacity/long_io_skill_profile.py",
)
diag = _load_module("capacity_long_io_profile_diag", ROOT / "scripts/capacity/diag.py")


def test_profile_contract_is_strict_and_hash_is_content_addressed() -> None:
    path = ROOT / "tests/capacity/profiles/long-io-skill-mixed.example.yml"
    profile, digest = profile_module.load_profile(path)
    assert profile.ladder == (1, 2)
    assert digest == profile_module.load_profile(path)[1]
    assert profile.download_bytes > 0 and profile.output_bytes > 0
    assert compile(profile_module.build_skill_script(), "<skill>", "exec") is not None

    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert profile_module.parse_profile(document) == profile
    for mutate in (
        lambda item: {**item, "unknown": 1},
        lambda item: {k: v for k, v in item.items() if k != "skill"},
        lambda item: {**item, "ladder": [2, 2]},
        lambda item: {**item, "ladder": [2, 1]},
        lambda item: {**item, "chat": {**item["chat"], "runs_per_step": 0}},
        lambda item: {**item, "chat": {**item["chat"], "latency_ms": True}},
        lambda item: {**item, "skill": {**item["skill"], "sleep_sec": float("nan")}},
        lambda item: {**item, "skill": {**item["skill"], "download_bytes": float("inf")}},
        lambda item: {**item, "run_timeout_sec": item["skill"]["sleep_sec"]},
    ):
        with pytest.raises(profile_module.ProfileError):
            profile_module.parse_profile(mutate(document))
    with pytest.raises(profile_module.ProfileError):
        profile_module.run_profile(profile, digest, ladder=[2, 1])


def test_histogram_and_replica_delta_helpers_use_real_prometheus_text() -> None:
    before_runtime = diag.parse_metrics(
        'output_registration_latency_seconds_count{stage="stage"} 0\n'
        'output_registration_latency_seconds_sum{stage="stage"} 0.0\n'
        "db_pool_size 2\n"
    )
    after_runtime = diag.parse_metrics(
        'output_registration_latency_seconds_count{stage="stage"} 2\n'
        'output_registration_latency_seconds_sum{stage="stage"} 0.04\n'
        'output_registration_latency_seconds_le_10ms{stage="stage"} 1\n'
        'output_registration_latency_seconds_le_50ms{stage="stage"} 2\n'
        "db_pool_size 5\n"
    )
    before_worker = diag.parse_metrics(
        'output_registration_latency_seconds_count{stage="stage"} 1\n'
        'output_registration_latency_seconds_sum{stage="stage"} 0.01\n'
        "db_pool_size 1\n"
    )
    after_worker = diag.parse_metrics(
        'output_registration_latency_seconds_count{stage="stage"} 3\n'
        'output_registration_latency_seconds_sum{stage="stage"} 0.05\n'
        'output_registration_latency_seconds_le_10ms{stage="stage"} 1\n'
        'output_registration_latency_seconds_le_50ms{stage="stage"} 3\n'
        "db_pool_size 4\n"
    )
    before = {"agent-runtime[0]": before_runtime, "agent-worker[0]": before_worker}
    after = {"agent-runtime[0]": after_runtime, "agent-worker[0]": after_worker}
    delta = profile_module._delta_samples(before, after)
    summaries = profile_module._histogram_summaries(delta, "output_registration_latency_seconds")
    assert summaries["stage=stage"]["count"] == 4
    assert summaries["stage=stage"]["p50_ms"] == 10.0
    assert summaries["stage=stage"]["p95_ms"] == 50.0
    assert profile_module._gauge_max(after, "db_pool_size") == 5.0
    assert profile_module._counter_sum(delta, "output_registration_latency_seconds_sum") == pytest.approx(
        0.08
    )
    with pytest.raises(profile_module.ProfileError):
        profile_module._delta_samples(before, {"agent-runtime[0]": after_runtime})


def test_latency_and_process_summaries_keep_required_fields() -> None:
    summary = profile_module._latency_summary([3.0, 1.0, 2.0])
    assert summary == {
        "count": 3,
        "p50_ms": 2.0,
        "p95_ms": 3.0,
        "max_ms": 3.0,
        "mean_ms": 2.0,
    }
    processes = profile_module._summarize_process_samples(
        [
            {
                "units": {"agent-runtime": {"cpu_percent": 10.0, "rss_bytes": 100}},
                "skill_children": 1,
                "harness": {"cpu_percent": 2.0, "rss_bytes": 50},
            },
            {
                "units": {"agent-runtime": {"cpu_percent": 30.0, "rss_bytes": 300}},
                "skill_children": 3,
                "harness": {"cpu_percent": 4.0, "rss_bytes": 70},
            },
        ]
    )
    assert processes["units"]["agent-runtime"]["cpu_percent_max"] == 30.0
    assert processes["units"]["agent-runtime"]["rss_bytes_max"] == 300
    assert processes["skill_child_process_peak"] == 3
    assert processes["sample_count"] == 2


def test_metric_label_audit_accepts_closed_labels_and_rejects_high_cardinality() -> None:
    good = [
        SimpleNamespace(
            name="local_skill_wait_total",
            labels={"state": "EXITED", "reason": "COMPLETED", "source": "ADMIN"},
        ),
        SimpleNamespace(name="db_pool_size", labels={}),
    ]
    audit = profile_module.audit_metric_labels(good)
    assert audit == {"ok": True, "checked_samples": 2, "violations": []}

    bad_samples = [
        SimpleNamespace(name="tool_calls_total", labels={"tool": "run-123e4567-e89b-12d3-a456-426614174000"}),
        SimpleNamespace(name="attachment_total", labels={"file": "/tmp/secret.txt"}),
        SimpleNamespace(name="model_total", labels={"credential": "sk-verysecret12345"}),
        SimpleNamespace(name="tool_calls_total", labels={"run_id": "abc"}),
        SimpleNamespace(name="tool_calls_total", labels={"tool": "x" * 80}),
    ]
    audit = profile_module.audit_metric_labels(bad_samples)
    assert audit["ok"] is False
    assert len(audit["violations"]) == 5


def _minimal_report() -> dict[str, Any]:
    step = {
        "n": 1,
        "workload": {"long_skill_runs": 1, "chat_runs": 1},
        "runs": {
            "chat": {
                "count": 1,
                "completed": 1,
                "failed": 0,
                "errors": [],
                "first_delta_ms": {"p95_ms": 5.0},
            },
            "skill": {
                "count": 1,
                "completed": 1,
                "failed": 0,
                "errors": [],
                "final_ms": {"p95_ms": 10.0},
            },
        },
        "skill_stages_ms": {},
        "skill_execution_ms": {},
        "local_skill_wait": {},
        "output_registration": {"counts": {}, "bytes": {}, "latency_ms": {}},
        "document_parse": {},
        "runtime": {
            "admission_total": {},
            "first_delta_ms": {},
            "db_pool": {},
            "event_batch": {},
            "redis": {"commands": 1},
            "event_loop_lag_ms": {},
            "processes": {"units": {}},
        },
        "controlled_http": {},
        "runs_detail": [],
        "label_audit": {"ok": True},
    }
    return {
        "schema_version": 1,
        "profile": {"name": "p", "hash": "h"},
        "environment": {"platform": "local-isolated-stack"},
        "steps": [step],
        "summary": {
            "elapsed_sec": 1,
            "ladder": [1],
            "total_runs": 2,
            "all_completed": True,
        },
    }


def test_report_schema_and_markdown_render_complete_sections() -> None:
    report = _minimal_report()
    assert profile_module.report_schema_errors(report) == []
    markdown = profile_module.render_markdown(report)
    assert "Long-IO Skill mixed capacity report" in markdown
    assert "| N | skill runs | chat runs |" in markdown
    broken = json.loads(json.dumps(report))
    del broken["steps"][0]["runtime"]["redis"]
    assert any("runtime missing redis" in error for error in profile_module.report_schema_errors(broken))


def test_runtime_report_reconciles_pool_window_and_groups_by_outcome() -> None:
    phases = (
        "enqueue", "queue", "flush", "lock", "conversation_lock", "run_lock",
        "continuation_lock", "clock", "seq", "insert", "commit",
    )
    rows = [
        'db_pool_checkout_total{status="ok"} 3',
        'db_pool_checkout_total{status="timeout"} 1',
        "event_batch_events_total 5",
        "event_batch_flushes_total 2",
    ]
    for name, labels, count in (
        ("db_pool_checkout", "", 4),
        ("db_connection_hold", "", 2),
        ("event_batch_wait", '{status="ok"}', 3),
        ("event_batch_wait", '{status="failed"}', 1),
        ("event_batch_wake", '{status="failed"}', 1),
        *((f"event_batch_{phase}", "", 2) for phase in phases),
    ):
        rows.extend((
            f"{name}_seconds_count{labels} {count}",
            f"{name}_seconds_sum{labels} {count * 0.002}",
            f"{name}_seconds_le_10ms{labels} {count}",
        ))
    samples = diag.parse_metrics("\n".join(rows))
    runtime = profile_module._runtime_metrics(samples, {}, 1.0, 0, {}, [])
    pool, batch = runtime["db_pool"], runtime["event_batch"]
    assert pool["checkouts"] == {"status=ok": 3, "status=timeout": 1}
    assert pool["returns"] == 2 and pool["checked_out_delta"] == 1
    assert pool["checkout_ms"]["all"]["count"] == 4
    assert pool["hold_ms"]["all"]["count"] == 2
    assert batch["groups"] == {"status=ok": 3, "status=failed": 1}
    assert batch["events"] == 5 and batch["flushes"] == 2
    assert batch["wait_ms"]["status=ok"]["count"] == 3
    assert batch["wake_ms"]["status=failed"]["count"] == 1
    for phase in phases:
        assert batch[f"{phase}_ms"]["all"]["mean_ms"] == 2.0
    report = _minimal_report()
    report["steps"][0]["runtime"] = runtime
    markdown = profile_module.render_markdown(report)
    assert "| 1 | 3 | 1 | 0 | 0 | 2 | 1 |" in markdown
    assert "| db_pool | hold | all | 2 |" in markdown
    assert "| event_batch | wait | status=failed | 1 |" in markdown


# --------------------------------------------------------------------------------------
# Regression guards (B-03)
# --------------------------------------------------------------------------------------

_EXECUTION_CONCURRENCY_BASELINE = {
    "build/helm-build/muad-agent-runtime/values.yaml": 8,
    "build/helm-build/muad-agent-worker/values.yaml": 8,
}
_SETTINGS_CONCURRENCY_BASELINE = {
    "runtime_execution_concurrency": 256,
    "worker_execution_concurrency": 8,
}


def _concurrency_violations(sources: dict[str, str]) -> list[str]:
    violations: list[str] = []
    for path, source in sources.items():
        tree = ast.parse(source, filename=path)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        name = target.id.upper()
                        if "SKILL" in name and any(
                            marker in name for marker in ("CONCURRENCY", "INFLIGHT", "SEMAPHORE", "PARALLEL")
                        ):
                            violations.append(f"{path}: fixed Skill concurrency name {target.id}")
            if isinstance(node, ast.Call):
                func = node.func
                func_name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if func_name == "Semaphore" and "skill" in path.lower():
                    violations.append(f"{path}:{node.lineno}: Skill path must not add a Semaphore")
    return violations


def test_guard_rejects_new_fixed_skill_concurrency_limit() -> None:
    real = {
        "apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py": (
            ROOT / "apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py"
        ).read_text(encoding="utf-8"),
        "apps/agent-runtime/src/muad_agent_runtime/application/local_skill_supervisor.py": (
            ROOT / "apps/agent-runtime/src/muad_agent_runtime/application/local_skill_supervisor.py"
        ).read_text(encoding="utf-8"),
        "apps/agent-runtime/src/muad_agent_runtime/application/async_tools/local_skill_wait.py": (
            ROOT / "apps/agent-runtime/src/muad_agent_runtime/application/async_tools/local_skill_wait.py"
        ).read_text(encoding="utf-8"),
    }
    assert _concurrency_violations(real) == []
    bad = {
        "apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py": (
            "MAX_SKILL_CONCURRENCY = 4\n"
            "SEMAPHORE = asyncio.Semaphore(4)\n"
        ),
        "apps/agent-runtime/src/muad_agent_runtime/application/other.py": "LIMIT = 3\n",
    }
    assert len(_concurrency_violations(bad)) == 2


def test_guard_rejects_lowered_execution_concurrency_defaults() -> None:
    def violations(helm: dict[str, int], settings: dict[str, int]) -> list[str]:
        issues = []
        for path, minimum in _EXECUTION_CONCURRENCY_BASELINE.items():
            if helm.get(path, 0) < minimum:
                issues.append(f"{path}: executionConcurrency {helm.get(path)} < {minimum}")
        for name, minimum in _SETTINGS_CONCURRENCY_BASELINE.items():
            if settings.get(name, 0) < minimum:
                issues.append(f"SharedSettings.{name} {settings.get(name)} < {minimum}")
        return issues

    helm = {
        path: int(
            yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))["service"][
                "executionConcurrency"
            ]
        )
        for path in _EXECUTION_CONCURRENCY_BASELINE
    }
    settings_source = (ROOT / "packages/common/src/muad_common/settings.py").read_text(
        encoding="utf-8"
    )
    settings = {
        name: int(match)
        for name, match in zip(
            _SETTINGS_CONCURRENCY_BASELINE,
            [
                _default_int(settings_source, name)
                for name in _SETTINGS_CONCURRENCY_BASELINE
            ],
            strict=True,
        )
    }
    assert violations(helm, settings) == []
    lowered_helm = {**helm, "build/helm-build/muad-agent-runtime/values.yaml": 4}
    assert violations(lowered_helm, settings)
    lowered_settings = {**settings, "runtime_execution_concurrency": 128}
    assert violations(helm, lowered_settings)


def _default_int(source: str, field_name: str) -> int:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == field_name and node.value is not None:
                for child in ast.walk(node.value):
                    if isinstance(child, ast.keyword) and child.arg == "default":
                        assert isinstance(child.value, ast.Constant) and isinstance(child.value.value, int)
                        return child.value.value
                    if isinstance(child, ast.Call):
                        for arg in child.args:
                            if isinstance(arg, ast.Constant) and isinstance(arg.value, int):
                                return arg.value
    raise AssertionError(f"default for {field_name} not found")


def _function_calls_and_reads(source: str, function_name: str) -> tuple[set[str], list[str]]:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name:
            calls: set[str] = set()
            bad_reads: list[str] = []
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    func = child.func
                    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                    calls.add(name)
                    if name == "to_thread" and child.args and isinstance(child.args[0], ast.Attribute):
                        calls.add(child.args[0].attr)
                    if name == "read_bytes":
                        bad_reads.append(f"{function_name}: read_bytes()")
                    if name == "read" and (not child.args or (
                        isinstance(child.args[0], ast.Constant) and child.args[0].value in (None, 0, -1)
                    )):
                        bad_reads.append(f"{function_name}: unbounded read()")
            return calls, bad_reads
    raise AssertionError(f"{function_name} not found")


def test_guard_locks_streaming_output_registration_and_single_hash_pass() -> None:
    immutable = (ROOT / "packages/artifact-store/src/muad_artifact_store/immutable.py").read_text(
        encoding="utf-8"
    )
    contracts = (ROOT / "packages/agent-core/src/muad_agent_core/skill/contracts.py").read_text(
        encoding="utf-8"
    )
    output_service = (
        ROOT / "apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py"
    ).read_text(encoding="utf-8")

    calls, bad_reads = _function_calls_and_reads(immutable, "copy_stream_to_temp")
    assert bad_reads == []
    assert "STREAM_CHUNK_BYTES" in immutable
    assert "digest.update" in immutable and immutable.count("digest.update") == 1
    calls, bad_reads = _function_calls_and_reads(contracts, "checksum_file")
    assert bad_reads == [] and "read" in calls
    calls, bad_reads = _function_calls_and_reads(contracts, "collect_outputs")
    assert bad_reads == []
    calls, bad_reads = _function_calls_and_reads(output_service, "_stage_output_file")
    assert bad_reads == [] and "stage_stream" in calls
    calls, bad_reads = _function_calls_and_reads(output_service, "save_registered_file")
    assert bad_reads == [] and "_stage_and_register" in calls
    calls, bad_reads = _function_calls_and_reads(output_service, "_stage_and_register")
    assert bad_reads == [] and "_stage_output_file" in calls

    bad = 'def copy_stream_to_temp():\n    data = path.read_bytes()\n    return data\n'
    _, bad_reads = _function_calls_and_reads(bad, "copy_stream_to_temp")
    assert bad_reads


def test_guard_locks_sandbox_isolation_invariants() -> None:
    sandboxed = (ROOT / "packages/agent-core/src/muad_agent_core/skill/sandboxed.py").read_text(
        encoding="utf-8"
    )
    spec = (ROOT / "packages/agent-core/src/muad_agent_core/sandbox/spec.py").read_text(
        encoding="utf-8"
    )
    assert 'script.suffix.lower() != ".py" and getattr(runner, "name", "") != "bwrap"' in sandboxed
    assert (
        'raise SkillExecutionError("JavaScript requires an isolated sandbox", '
        'code="SANDBOX_UNAVAILABLE")'
    ) in sandboxed
    assert "dev_unsafe=allow_dev_unsafe" in sandboxed
    assert 'policy=replace(policy, network=not offline and request.review_target is None)' in sandboxed
    tree = ast.parse(spec)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "for_source":
            dev_args = [arg for arg in (*node.args.args, *node.args.kwonlyargs) if arg.arg == "dev_unsafe"]
            assert dev_args, "for_source must keep explicit dev_unsafe keyword"
            kw_default = None
            if dev_args[-1] in node.args.kwonlyargs:
                index = node.args.kwonlyargs.index(dev_args[-1])
                kw_default = node.args.kw_defaults[index]
            assert kw_default is None or not (
                isinstance(kw_default, ast.Constant) and kw_default.value is True
            )
    bad = sandboxed.replace("dev_unsafe=allow_dev_unsafe", "dev_unsafe=True")
    assert "dev_unsafe=allow_dev_unsafe" not in bad


def test_document_parse_metrics_catalog_is_closed_and_present_in_both_hosts() -> None:
    from muad_agent_runtime import metrics as runtime_metrics
    from muad_agent_worker import metrics as worker_metrics

    for module in (runtime_metrics, worker_metrics):
        catalog = {entry[0]: entry for entry in module.CATALOG}
        assert catalog["document_parse_total"][2] == ("status",)
        assert catalog["document_parse_inflight"][2] == ()
        parse_seconds = [
            entry for entry in module.CATALOG if entry[0] == "document_parse_seconds"
        ]
        assert parse_seconds and all(entry[2] == ("stage",) for entry in parse_seconds)
        assert callable(module.record_document_parse)
        assert catalog["output_registration_total"][2] == ("stage", "status")
        assert catalog["output_registration_bytes_total"][2] == ("stage",)
        assert catalog["output_hash_bytes_total"][2] == ("stage",)
        assert catalog["output_logical_read_bytes_total"][2] == ("stage",)
        latency = [
            entry for entry in module.CATALOG
            if entry[0] == "output_registration_latency_seconds"
        ]
        assert latency and all(entry[2] == ("stage",) for entry in latency)
        assert callable(module.record_output_registration)


def test_all_completed_requires_every_run_completed_with_db_status() -> None:
    def step(chat: dict[str, Any], skill: dict[str, Any]) -> dict[str, Any]:
        return {"runs": {"chat": chat, "skill": skill}}

    complete = {"count": 1, "completed": 1, "failed": 0, "errors": []}
    assert profile_module._all_completed([step(complete, complete)]) is True
    running = {"count": 1, "completed": 0, "failed": 0, "errors": []}
    assert profile_module._all_completed([step(running, complete)]) is False
    absent = {"count": 1, "completed": 0, "failed": 1, "errors": []}
    assert profile_module._all_completed([step(complete, absent)]) is False
    errored = {"count": 1, "completed": 1, "failed": 0, "errors": ["boom"]}
    assert profile_module._all_completed([step(complete, errored)]) is False


def test_profile_source_label_reflects_custom_path_and_no_undeclared_gauge() -> None:
    custom = Path("/tmp/custom-profile.yml")
    assert profile_module._profile_source_label(custom) == str(custom.resolve())
    assert profile_module._profile_source_label(profile_module.DEFAULT_PROFILE_PATH) == (
        "tests/capacity/profiles/long-io-skill-mixed.example.yml"
    )
    source = (ROOT / "scripts/capacity/long_io_skill_profile.py").read_text(encoding="utf-8")
    assert "output_registration_queue_depth" not in source


@pytest.mark.parametrize("failure", ["missing", "duplicate", "skill", "output", "wait", "eof"])
def test_business_evidence_rejects_false_success(failure: str) -> None:
    item = dict(run_id="r", terminal="COMPLETED", final_ms=1, error=None)
    row = dict(id="r", status="COMPLETED", error_code=None, calls=1,
               succeeded=1, output_bytes=2, waited=True)
    rows = [row]
    if failure == "missing":
        rows.clear()
    elif failure == "duplicate":
        rows.append(row)
    elif failure == "skill":
        row["succeeded"] = 0
    elif failure == "output":
        row["output_bytes"] = 0
    elif failure == "wait":
        row["waited"] = False
    else:
        item["terminal"] = None
    profile_module._verify_runs([item], rows, 1, 2, True)
    assert item["error"]


def test_failed_workload_writes_report_and_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    report = _minimal_report()
    report["summary"]["all_completed"] = False
    monkeypatch.setattr(profile_module, "run_profile", lambda *args, **kwargs: report)
    out = tmp_path / "failed.json"
    assert profile_module.main(["--json-out", str(out)]) == 1
    assert json.loads(out.read_text())["summary"]["all_completed"] is False


def test_process_snapshot_counts_only_current_stack_and_its_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processes = (
        "10 1 0.1 100\n"
        "11 10 2.5 200\n"
        "12 11 0.5 300\n"
        "20 1 30 5000\n"
    )
    monkeypatch.setattr(profile_module.subprocess, "check_output", lambda *a, **kw: processes)
    sample = profile_module._process_snapshot({11: "agent-runtime"})
    assert sample["units"] == {
        "agent-runtime": {"cpu_percent": 3.0, "rss_bytes": 500 * 1024, "process_count": 2}
    }
    assert sample["skill_children"] == 1


def test_run_evidence_supplies_ordered_skill_phases_in_one_tenant_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.acceptance.capacity import delivery_harness

    profile, _ = profile_module.load_profile(profile_module.DEFAULT_PROFILE_PATH)
    stack = SimpleNamespace(database_url="isolated", tenant_id="t1")
    skill, chat = uuid.uuid4(), uuid.uuid4()
    calls = []

    def query(url: str, sql: str, tenant: str, ids: list[uuid.UUID]) -> list[dict[str, Any]]:
        calls.append((url, tenant, ids))
        assert "tenant_id=$1" in sql and "ORDER BY seq" in sql
        row = dict(
            status="COMPLETED", error_code=None, calls=1, succeeded=1, waited=True,
            phases=["ASSISTANT_TURN", "TOOL_CALL_STARTED", "RUN_WAITING_TOOL", "TOOL_CALL",
                    "ASSISTANT_TURN", "RUN_COMPLETED"],
            times_ms=[10, 20, 40, 75, 90, 110],
        )
        return [dict(row, id=chat, output_bytes=None), dict(row, id=skill, output_bytes=profile.output_bytes)]

    monkeypatch.setattr(delivery_harness, "db_rows", query)
    results = [
        dict(
            run_id=str(run), terminal="COMPLETED", admission_ms=2,
            first_delta_ms=5, final_ms=100, error=None,
        )
        for run in (skill, chat)
    ]
    report, committed = profile_module._verified_runs(stack, profile, results, 1)
    assert calls == [("isolated", "t1", [skill, chat])]
    assert committed == profile.output_bytes
    assert report["skill_stages_ms"]["startup"]["count"] == 1
    assert report["skill_stages_ms"]["startup"]["max_ms"] == 10
    assert report["skill_stages_ms"]["wait"]["max_ms"] == 35
    assert report["runs"]["skill"]["completed"] == report["runs"]["chat"]["completed"] == 1


def test_redis_counter_rejects_invalid_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    import redis

    closed = []
    client = SimpleNamespace(info=lambda key: None, close=lambda: closed.append(True))
    monkeypatch.setattr(redis.Redis, "from_url", lambda *args, **kwargs: client)
    with pytest.raises(profile_module.ProfileError, match="commandstats"):
        profile_module._redis_command_total("isolated")
    assert closed == [True]
