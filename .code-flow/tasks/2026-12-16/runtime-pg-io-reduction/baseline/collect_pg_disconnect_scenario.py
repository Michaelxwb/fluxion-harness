#!/usr/bin/env python3
"""Collect real PG connection-outage recovery evidence for the perf gate."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from run_profile_baseline import (  # noqa: E402
    REPO_ROOT,
    _redis_snapshot,
    source_metadata,
)

from tests.acceptance.capacity.delivery_harness import (  # noqa: E402
    PROBE_API_KEY,
    ChatSession,
    bind_probe_credential,
    build_stack,
    create_datastore_handle,
    db_execute,
    db_rows,
    exchange_chat_session,
    seed_delivery_control,
    set_probe_behavior,
    wait_until,
)
from tests.acceptance.capacity.execution_support import EXECUTION_CADENCE_ENV  # noqa: E402
from tests.acceptance.capacity.test_capacity import (  # noqa: E402
    PublicStreamRead,
    create_conversation,
    read_public_stream,
    submit_message,
)
from tests.acceptance.capacity.test_stream_delivery import (  # noqa: E402
    event_rows,
    run_row,
)
from tests.capacity.profile import load_profile  # noqa: E402

WEBCHAT_ENTRY_PREFIX = "/api/v1/webchat/entries"
TERMINAL = ("COMPLETED", "FAILED", "CANCELLED")
WAIT_TIMEOUT_SEC = 120.0
PG_DELTAS = ("数据", "库连", "接中", "断后", "恢复", "继续")


def _single_runtime_profile() -> Any:
    profile = load_profile(REPO_ROOT / "tests/capacity/profiles/local-macbook-1000x1-sse.yml")
    assert profile.resources is not None
    replicas = {unit: 1 for unit in profile.resources.replica_counts}
    maxima = {
        unit: max(int(value), 1)
        for unit, value in profile.resources.max_replica_counts.items()
    }
    resources = replace(
        profile.resources,
        replica_counts=replicas,
        max_replica_counts=maxima,
        process_counts={unit: 1 for unit in replicas},
    )
    return replace(profile, resources=resources)


def _set_probe(probe_url: str) -> None:
    set_probe_behavior(
        probe_url,
        {
            "latency_ms": 2000,
            "chunk_interval_ms": 400,
            "deltas": list(PG_DELTAS),
        },
        api_key=PROBE_API_KEY,
    )


def _wait_terminal(database_url: str, run_id: str, timeout: float = 120.0) -> dict[str, Any]:
    wait_until(
        lambda: run_row(database_url, run_id)["status"] in TERMINAL,
        what=f"Run {run_id} 未在超时内到达终态",
        timeout=timeout,
    )
    return dict(run_row(database_url, run_id))


def _single_terminal(database_url: str, run_id: str) -> tuple[bool, int, int]:
    terminals = event_rows(database_url, run_id, "run.completed") + event_rows(
        database_url, run_id, "run.failed"
    )
    rows = db_rows(
        database_url,
        "SELECT count(*) AS total, count(DISTINCT delivery_key) AS keys"
        " FROM runtime.channel_notification WHERE run_id = $1",
        uuid.UUID(run_id),
    )
    total = int(rows[0]["total"])
    keys = int(rows[0]["keys"])
    return len(terminals) == 1 and total == 1 and keys == 1, len(terminals), total


def _read_until_frames(
    base_url: str, session: ChatSession, run_id: str, min_frames: int = 1
) -> tuple[PublicStreamRead, threading.Thread]:
    read = PublicStreamRead()

    def until(item: PublicStreamRead) -> bool:
        return item.terminal is not None or len(item.frames) >= min_frames

    def reader() -> None:
        read_public_stream(
            base_url,
            session,
            run_id,
            after_seq=0,
            until=until,
            sink=read,
            timeout_sec=WAIT_TIMEOUT_SEC,
        )

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    return read, thread


def collect(*, output: Path) -> dict[str, Any]:
    source = source_metadata()
    started_at = datetime.now(UTC).isoformat()
    root = Path("/tmp") / f"pg-disconnect-{int(time.time())}"
    root.mkdir(parents=True, exist_ok=True)
    datastore = create_datastore_handle()
    stack = build_stack(
        root=root,
        profile=_single_runtime_profile(),
        datastore=datastore,
        service_env=EXECUTION_CADENCE_ENV,
    )
    try:
        previous_redis_url = os.environ.get("REDIS_URL")
        os.environ["REDIS_URL"] = datastore.redis_url
        try:
            seeded = seed_delivery_control(datastore.database_url, stack.tenant_id)
        finally:
            if previous_redis_url is None:
                os.environ.pop("REDIS_URL", None)
            else:
                os.environ["REDIS_URL"] = previous_redis_url
        stack.start()
        bind_probe_credential(
            datastore.database_url, seeded.credential_id, f"{stack.model_probe.url}/v1"
        )
        _set_probe(stack.model_probe.url)
        session = exchange_chat_session(stack.proxy.url, seeded.token, seeded.user_id)
        conversation_id = create_conversation(stack.proxy.url, session, seeded.entry_id)
        run_id = submit_message(
            stack.proxy.url, session, seeded.entry_id, conversation_id, "PG 连接中断"
        )
        first, thread = _read_until_frames(stack.proxy.url, session, run_id)
        wait_until(
            lambda: len(first.frames) >= 1,
            what="公开 SSE 未在超时内收到首帧",
            timeout=60.0,
        )
        wait_until(
            lambda: run_row(stack.database_url, run_id)["status"] == "RUNNING",
            what="Run 未进入 RUNNING",
            timeout=30.0,
        )
        db_execute(
            stack.database_url,
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()",
        )
        thread.join(timeout=30.0)
        terminal = _wait_terminal(stack.database_url, run_id, timeout=120.0)
        single, terminal_events, notification_rows = _single_terminal(
            stack.database_url, run_id
        )
        recovered_conversation = create_conversation(
            stack.proxy.url, session, seeded.entry_id
        )
        recovered_run = submit_message(
            stack.proxy.url,
            session,
            seeded.entry_id,
            recovered_conversation,
            "PG 恢复后提问",
        )
        recovered = read_public_stream(
            stack.proxy.url, session, recovered_run, timeout_sec=WAIT_TIMEOUT_SEC
        )
        recover_single, recover_events, recover_notifications = _single_terminal(
            stack.database_url, recovered_run
        )
        recovered_ok = recovered.terminal == "COMPLETED"
        recovered_runs = 1 + (1 if recovered_ok else 0)
        no_duplicate = bool(single and recover_single)
        status = "passed" if recovered_ok and no_duplicate and terminal["status"] in TERMINAL else "failed"
        summary = {
            "status": status,
            "recovered_runs": recovered_runs,
            "no_duplicate_terminal": no_duplicate,
            "interrupted_run_status": terminal["status"],
            "terminal_events": terminal_events,
            "notification_rows": notification_rows,
            "recovered_run_terminal_events": recover_events,
            "recovered_run_notifications": recover_notifications,
        }
        redis_meta = dict(_redis_snapshot(datastore.redis_url).get("meta", {}))
        document = {
            "scenario": "pg_disconnect_recovery",
            "scenario_mode": "fault",
            "source": source,
            "captured_at": started_at,
            "environment": {
                "pg_version": str(
                    db_rows(
                        stack.database_url,
                        "SELECT current_setting('server_version') AS version",
                    )[0]["version"]
                ),
                "pg_block_size": int(
                    db_rows(
                        stack.database_url,
                        "SELECT current_setting('block_size') AS block_size",
                    )[0]["block_size"]
                ),
                "redis_version": str(redis_meta.get("redis_version", "unknown")),
                "redis_role": str(redis_meta.get("role", "unknown")),
            },
            "summary": summary,
            "details": {
                "run_id": run_id,
                "recovered_run_id": recovered_run,
                "first_stream_error": first.error,
                "recovered_stream_error": recovered.error,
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
    args = parser.parse_args()
    document = collect(output=Path(args.output))
    print(json.dumps(document["summary"], ensure_ascii=False, indent=2))
    return 0 if document["summary"]["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
