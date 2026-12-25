"""长 IO/输出复制/共享树基线测量的可复跑契约（TASK-010：I03/I04/I07）。

真实边界：使用真实 `copy_stream_to_temp`、`checksum_file`、`scan_workspace_usage` 与
`WorkspaceLayout`，本地临时目录真实读写；不启动 PG/Redis，不修改生产路径。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_script(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


measurements = _load_script(
    "capacity_long_io_skill_measurements_script",
    "scripts/capacity/long_io_skill_measurements.py",
)


def _run_isolated(callable_obj, *args, **kwargs):
    """Run a sync helper that calls asyncio.run outside pytest's event-loop thread."""
    outcome: list[object] = []
    failure: list[BaseException] = []

    def runner() -> None:
        try:
            outcome.append(callable_obj(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001 - re-raise verbatim
            failure.append(exc)

    thread = threading.Thread(target=runner)
    thread.start()
    thread.join()
    if failure:
        raise failure[0]
    return outcome[0]


def _run_small_report() -> dict[str, object]:
    return _run_isolated(
        measurements.run_measurements,
        size=256 * 1024,
        repeats=2,
        large_bytes=128 * 1024,
        large_files=2,
        small_bytes=4096,
        small_files=6,
        concurrency=2,
        scan_files=12,
    )


def test_copy_strategies_report_samples_and_keep_default_without_target_proof(
    tmp_path: Path,
) -> None:
    staging = tmp_path / "mounted"
    staging.mkdir()
    existing = staging / ".measure-chunked.tmp"
    existing.write_bytes(b"other measurement")
    report = measurements.measure_copy_strategies(
        tmp_path, size=256 * 1024, repeats=2, staging_dir=staging
    )
    assert list(staging.iterdir()) == [existing]
    assert existing.read_bytes() == b"other measurement"
    assert report["checksum_mismatch_rejected"] is True
    assert report["cross_volume_verified"] is False
    strategies = {item["strategy"]: item for item in report["strategies"]}
    assert set(strategies) == {"chunked", "sendfile", "copy_file_range"}
    chunked = strategies["chunked"]
    assert chunked["supported"] is True
    assert len(chunked["samples_ms"]) == 2
    assert chunked["p50_ms"] <= chunked["p95_ms"]
    assert chunked["bytes"] == 256 * 1024
    assert chunked["hash_bytes_per_copy"] == 256 * 1024
    assert chunked["logical_read_bytes_per_copy"] == 256 * 1024
    assert len(chunked["cpu_seconds_samples"]) == 2
    for item in strategies.values():
        if item["supported"]:
            assert len(item["samples_ms"]) == 2
            assert item["p95_ms"] > 0
            assert item["checksum_equivalent"] is True
            assert item["hash_bytes_per_copy"] > 0
    assert report["gate"]["min_p95_speedup"] == measurements.COPY_BENEFIT_GATE
    assert report["production_change"] == "none"
    # 本地同设备不能证明目标 NFS 跨卷语义，因此不得自动切换复制路径。
    if report["gate"]["gate_passed_locally"]:
        assert report["decision"] == "candidate_only_requires_target_nfs_review"
    else:
        assert report["decision"] == "keep_copy_stream_to_temp_default"


def test_concurrency_report_measures_wait_lag_cancel_and_lock_state(
    tmp_path: Path,
) -> None:
    report = _run_isolated(
        measurements.measure_concurrency,
        tmp_path,
        large_bytes=128 * 1024,
        large_files=2,
        small_bytes=4096,
        small_files=6,
        concurrency=2,
    )
    baseline = report["baseline"]
    concurrent = report["concurrent"]
    for section, concurrency in ((baseline, 1), (concurrent, 2)):
        assert section["concurrency"] == concurrency
        assert len(section["samples_ms"]) == 8
        assert section["p50_ms"] <= section["p95_ms"] <= section["max_ms"]
        assert section["thread_wait_p95_ms"] >= 0
        assert section["event_loop_lag_max_ms"] >= 0
        assert section["max_in_flight"] <= concurrency
        assert section["throughput_mb_s"] > 0
        assert section["cpu_seconds"] >= 0
        assert section["peak_rss_bytes"] > 0
        assert section["hash_bytes_total"] == 2 * 128 * 1024 + 6 * 4096
    assert report["cancel_exits_await_promptly"] is True
    assert report["lock_state"]["staging_holds_db_connection"] is False
    assert "append" in report["lock_state"]["append_exception"]
    assert report["decision"] in (
        "keep_asyncio_to_thread_no_limiter",
        "review_limiter_required",
    )
    assert report["production_change"] == "none"


def test_cancel_probe_propagates_copy_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(measurements, "copy_stream_to_temp", fail)
    with pytest.raises(OSError, match="disk unavailable"):
        _run_isolated(asyncio.run, measurements._measure_cancel_wait(4096))


def test_shared_tree_scan_and_boundaries_match_existing_layout(
    tmp_path: Path,
) -> None:
    report = measurements.measure_shared_tree(tmp_path, files=12, repeats=2)
    assert report["file_count"] == 12
    assert report["bytes"] == 2 * 64 * 1024 + 10 * 1024
    assert len(report["samples_ms"]) == 2
    assert report["p50_ms"] <= report["p95_ms"]
    assert report["file_limit_early_exit"] == {
        "limit": 6,
        "file_count": 7,
        "truncated": True,
    }
    boundaries = report["boundaries"]
    assert boundaries["data_dir_shared_across_executions"] is True
    assert boundaries["output_dir_isolated_per_execution"] is True
    assert boundaries["cross_agent_data_distinct"] is True
    assert "skill-drafts" in boundaries["draft_entries_hidden_from_formal_sandbox"]
    assert boundaries["ttl_policy_unchanged"] is True
    assert boundaries["credential_isolation_unchanged"] is True
    assert report["lease"]["measured"] is False
    assert report["production_change"] == "none"


def test_full_report_and_cli_json_are_reproducible(
    tmp_path: Path, capsys
) -> None:
    output = tmp_path / "long-io.json"
    code = _run_isolated(
        measurements.main,
        [
            "--size-mib",
            "0.25",
            "--repeats",
            "1",
            "--large-bytes",
            str(64 * 1024),
            "--large-files",
            "1",
            "--small-bytes",
            "2048",
            "--small-files",
            "2",
            "--concurrency",
            "2",
            "--scan-files",
            "4",
            "--json-out",
            str(output),
        ],
    )
    assert code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert json.loads(capsys.readouterr().out) == payload
    assert payload["environment"]["target_nfs_verified"] is False
    assert set(payload) == {
        "environment",
        "i03_copy",
        "i04_concurrency",
        "i07_shared_tree",
    }
