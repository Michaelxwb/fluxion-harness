#!/usr/bin/env python3
"""Collect real multi-replica idle PG/Redis activity for the perf gate.

Starts an isolated four-unit stack with two agent-runtime replicas, seeds a tenant,
then measures PG statements/commits and runtime maintenance metrics over an idle window.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from run_profile_baseline import (  # noqa: E402
    REPO_ROOT,
    _dsn,
    _metrics_values,
    _redis_snapshot,
    _scrape_metrics,
    pg_snapshot,
    source_metadata,
)

from tests.acceptance.capacity.delivery_harness import (  # noqa: E402
    create_datastore_handle,
    seed_delivery_control,
)
from tests.acceptance.capacity.stack import CapacityStack  # noqa: E402
from tests.capacity.profile import load_profile  # noqa: E402


def _two_runtime_profile() -> Any:
    profile = load_profile(REPO_ROOT / "tests/capacity/profiles/local-macbook-1000x1-sse.yml")
    assert profile.resources is not None
    replicas = dict(profile.resources.replica_counts)
    replicas.update(
        {
            "console-platform": 1,
            "agent-runtime": 2,
            "agent-worker": 1,
            "im-gateway": 1,
        }
    )
    maxima = dict(profile.resources.max_replica_counts)
    for unit, wanted in replicas.items():
        maxima[unit] = max(int(maxima.get(unit, wanted)), wanted)
    process_counts = {unit: 1 for unit in replicas}
    resources = replace(
        profile.resources,
        replica_counts=replicas,
        max_replica_counts=maxima,
        process_counts=process_counts,
    )
    return replace(profile, resources=resources)


def _sum_metric(values: dict[str, float], needle: str) -> float:
    return sum(value for key, value in values.items() if needle in key)


def collect(*, idle_sec: float, output: Path) -> dict[str, Any]:
    source = source_metadata()
    started_at = datetime.now(UTC).isoformat()
    root = Path("/tmp") / f"idle-multi-replica-{int(time.time())}"
    root.mkdir(parents=True, exist_ok=True)
    datastore = create_datastore_handle()
    stack = CapacityStack(
        root=root,
        profile=_two_runtime_profile(),
        datastore=datastore,
        service_env={
            unit: {
                "SANDBOX_MODE": "dev-unsafe",
                "ENV": "dev",
                "WORKSPACE_ROOT": str(root / "workspaces"),
            }
            for unit in ("console-platform", "agent-runtime", "agent-worker", "im-gateway")
        },
    )
    try:
        previous_redis_url = os.environ.get("REDIS_URL")
        os.environ["REDIS_URL"] = datastore.redis_url
        try:
            seed_delivery_control(
                datastore.database_url,
                stack.tenant_id,
                artifacts_root=stack.artifacts_root,
                skill_execution_mode="SYNC",
                platform_settings={
                    "agent": {"max_turns": 300, "max_tool_calls": 300, "deadline_ms": 3_600_000},
                    "model_pool": {"dispatch_epoch_sec": 3600},
                    "capacity": {"model_wait_timeout_sec": 30},
                },
            )
        finally:
            if previous_redis_url is None:
                os.environ.pop("REDIS_URL", None)
            else:
                os.environ["REDIS_URL"] = previous_redis_url
        stack.start()
        runtime_urls = stack.urls_of("agent-runtime")
        if len(runtime_urls) != 2:
            raise RuntimeError(f"expected 2 runtime replicas, got {len(runtime_urls)}")
        time.sleep(3.0)
        admin_dsn = _dsn(datastore.admin_database_url)
        before_metrics = {url: _metrics_values(_scrape_metrics(url)) for url in runtime_urls}
        before = pg_snapshot(admin_dsn, datastore.name)
        redis_meta = dict(_redis_snapshot(datastore.redis_url).get("meta", {}))
        started = time.monotonic()
        time.sleep(idle_sec)
        after = pg_snapshot(admin_dsn, datastore.name)
        elapsed = time.monotonic() - started
        after_metrics = {url: _metrics_values(_scrape_metrics(url)) for url in runtime_urls}
        statement_deltas: list[dict[str, Any]] = []
        total_queries = 0
        evidence_queries = 0
        for queryid in set(before["statements"]) | set(after["statements"]):
            before_row = before["statements"].get(queryid, {})
            after_row = after["statements"].get(queryid, {})
            calls = int(after_row.get("calls", 0)) - int(before_row.get("calls", 0))
            if calls <= 0:
                continue
            query_text = str((after_row or before_row).get("query", ""))
            total_queries += calls
            if "model_call_evidence" in query_text:
                evidence_queries += calls
            statement_deltas.append({"query": query_text[:300], "calls": calls})
        commits = int(after["counters"]["xact_commit"]) - int(before["counters"]["xact_commit"])
        per_replica: dict[str, dict[str, float]] = {}
        maintenance_failed = 0.0
        maintenance_ticks = 0.0
        for index, url in enumerate(runtime_urls):
            delta = {}
            for key in set(before_metrics[url]) | set(after_metrics[url]):
                value = after_metrics[url].get(key, 0.0) - before_metrics[url].get(key, 0.0)
                if abs(value) > 1e-12:
                    delta[key] = value
            per_replica[f"runtime-{index}"] = {
                "maintenance_ticks": _sum_metric(delta, "runtime_maintenance_total"),
                "maintenance_failed": _sum_metric(delta, "status=\"failed\""),
                "wakeup_events": _sum_metric(delta, "event_tail_hub_total"),
            }
            maintenance_ticks += per_replica[f"runtime-{index}"]["maintenance_ticks"]
            maintenance_failed += per_replica[f"runtime-{index}"]["maintenance_failed"]
        status = (
            "passed"
            if evidence_queries == 0 and maintenance_failed == 0 and len(runtime_urls) == 2
            else "failed"
        )
        summary = {
            "status": status,
            "runtime_replicas": len(runtime_urls),
            "idle_pg_queries": total_queries,
            "evidence_queries": evidence_queries,
            "idle_sec": round(elapsed, 3),
            "idle_commits": commits,
            "maintenance_ticks": round(maintenance_ticks, 1),
            "maintenance_failed": round(maintenance_failed, 1),
        }
        document = {
            "scenario": "idle_multi_replica",
            "scenario_mode": "normal",
            "source": source,
            "captured_at": started_at,
            "environment": {
                "pg_version": str(before.get("server_version", "unknown")),
                "pg_block_size": int(before.get("block_size", 0)),
                "redis_version": str(redis_meta.get("redis_version", "unknown")),
                "redis_role": str(redis_meta.get("role", "unknown")),
            },
            "summary": summary,
            "details": {
                "per_replica": per_replica,
                "statements": sorted(
                    statement_deltas, key=lambda item: -int(item["calls"])
                )[:30],
            },
        }
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
        return document
    finally:
        try:
            stack.teardown()
        except BaseException as exc:  # noqa: BLE001
            print(f"teardown failed: {type(exc).__name__}: {exc}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--idle-sec", type=float, default=10.0)
    args = parser.parse_args()
    document = collect(idle_sec=args.idle_sec, output=Path(args.output))
    print(json.dumps(document["summary"], ensure_ascii=False, indent=2))
    return 0 if document["summary"]["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
