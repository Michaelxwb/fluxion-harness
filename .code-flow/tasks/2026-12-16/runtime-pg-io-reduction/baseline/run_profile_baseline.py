#!/usr/bin/env python3
"""单 Run 真实链路基线：复刻线上 194 次模型调用 + 193 次工具调用形态。

只启动隔离的四单元验收栈（独立空库 + 独立 Redis 号位），不起 dev 服务、不碰生产。
模型侧由脚本化 HTTP 探针驱动 OpenAI-compatible 流式协议；工具侧走真实 Runtime 工具链：
Skill 资源读取/搜索、skill_draft、workspace shell、draft shell、SYNC Skill 执行。

输出：Run 墙钟、PG 语句/事务数（基于 pg_stat_statements 扣空闲背景）、活动事务年龄峰值、
Runtime /metrics 前后快照、Run 事件与审计行数。结果落 JSON，供优化后同一脚本 A/B。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPO_ROOT = next(
    parent for parent in Path(__file__).resolve().parents if (parent / "tests").is_dir()
)
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import asyncpg  # noqa: E402
import httpx  # noqa: E402
import redis as redis_sync  # noqa: E402

from tests.acceptance.capacity.delivery_harness import (  # noqa: E402
    SeededDelivery,
    bind_probe_credential,
    create_datastore_handle,
    db_rows,
    db_scalar,
    seed_delivery_control,
)
from tests.acceptance.capacity.execution_support import (  # noqa: E402
    http_client,
    post_run,
)
from tests.acceptance.capacity.stack import (  # noqa: E402
    UNITS,
    CapacityStack,
    run_async,
)
from tests.capacity.metrics import parse_prometheus_text, summarize_latencies  # noqa: E402

TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED", "BUDGET_EXCEEDED", "NO_PROGRESS", "TOOL_FAILURE"})
MONITOR_MARKER = "/* baseline_monitor */"
MISSING_MARKER = "/* baseline_missing */"
BASELINE_SCHEMA_VERSION = 2
SOURCE_DIGEST_DIRS = ("apps", "packages", "migrations")
SOURCE_DIGEST_SUFFIXES = frozenset(
    {".py", ".ts", ".tsx", ".sql", ".json", ".toml", ".ini", ".yaml", ".yml"}
)
SOURCE_DIGEST_SKIPPED_PARTS = frozenset({"__pycache__", "node_modules", "dist", ".venv"})


def compute_source_digest(root: Path = REPO_ROOT) -> str:
    """Content digest of production source (apps/packages/migrations)."""
    digest = hashlib.sha256()
    paths: list[Path] = []
    for base in SOURCE_DIGEST_DIRS:
        directory = root / base
        if not directory.is_dir():
            continue
        for path in directory.rglob("*"):
            if not path.is_file() or path.suffix not in SOURCE_DIGEST_SUFFIXES:
                continue
            parts = path.relative_to(root).parts
            if any(part in SOURCE_DIGEST_SKIPPED_PARTS for part in parts):
                continue
            paths.append(path)
    for path in sorted(paths, key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def source_metadata(root: Path = REPO_ROOT) -> dict[str, str]:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        revision = completed.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        revision = "unknown"
    return {"revision": revision, "digest": compute_source_digest(root)}
EVIDENCE_TABLE = "runtime.model_call_evidence"
SCENARIO_MODES = frozenset({"normal", "fault"})
DEFAULT_GATE_POLICY: dict[str, Any] = {
    "min_repeats": 2,
    "min_io_reduction_fraction": 0.05,
    "latency_tolerance_fraction": 0.0,
    "throughput_tolerance_fraction": 0.0,
    "near_zero_floor": 0.0,
    "expected_mode": "normal",
}


def _dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


# --------------------------------------------------------------------------------------
# 脚本化模型探针（OpenAI-compatible SSE；按调用序号消耗工具调用序列）
# --------------------------------------------------------------------------------------


def _usage() -> dict[str, int]:
    return {"prompt_tokens": 300, "completion_tokens": 8, "total_tokens": 308}


def _delta_chunk(model: str, text: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-baseline-probe",
        "object": "chat.completion.chunk",
        "model": model,
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
    }


def _tool_chunk(
    model: str, call_id: str, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-baseline-probe",
        "object": "chat.completion.chunk",
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(arguments, ensure_ascii=False),
                            },
                        }
                    ]
                },
                "finish_reason": None,
            }
        ],
    }


def _final_chunk(model: str, finish_reason: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-baseline-probe",
        "object": "chat.completion.chunk",
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        "usage": _usage(),
    }


@dataclass(frozen=True, slots=True)
class ScriptedCall:
    kind: str
    name: str
    arguments: dict[str, Any]


class ScriptedProbeServer:
    """真实 HTTP 服务器：主 Agent 调用按序返回工具调用，最后一个返回正文。"""

    def __init__(self, calls: list[ScriptedCall], *, final_text: str = "基线执行完成") -> None:
        self._calls = list(calls)
        self._final_text = final_text
        self._lock = threading.Lock()
        self._main_index = 0
        self._summary_calls = 0
        self._main_calls = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._build_server()

    def _build_server(self) -> None:
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/healthz":
                    self._write_json(200, {"status": "ok"})
                    return
                self._write_json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    self._write_json(400, {"error": "invalid json"})
                    return
                if self.path != "/v1/chat/completions":
                    self._write_json(404, {"error": "not found"})
                    return
                endpoint._handle_chat(self, body if isinstance(body, dict) else {})

            def _write_json(self, status: int, payload: dict[str, Any]) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        self._server = server

    def start(self) -> str:
        assert self._server is not None
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._server = None

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "main_calls": self._main_calls,
                "tool_calls_returned": min(self._main_index, len(self._calls)),
                "summary_calls": self._summary_calls,
            }

    def _handle_chat(self, handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        model = str(body.get("model") or "gpt-4o-mini")
        tools = body.get("tools")
        is_agent_call = isinstance(tools, list) and len(tools) > 0
        tool_call: ScriptedCall | None = None
        if is_agent_call:
            with self._lock:
                idx = self._main_index
                self._main_index += 1
                self._main_calls += 1
            if idx < len(self._calls):
                tool_call = self._calls[idx]
        else:
            with self._lock:
                self._summary_calls += 1

        stream = body.get("stream") is True
        if stream:
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.close_connection = True
            if tool_call is not None:
                call_id = f"call_baseline_{self._main_index}"
                chunks = [
                    _tool_chunk(model, call_id, tool_call.name, tool_call.arguments),
                    _final_chunk(model, "tool_calls"),
                ]
            elif is_agent_call:
                chunks = [_delta_chunk(model, self._final_text), _final_chunk(model, "stop")]
            else:
                chunks = [_delta_chunk(model, "baseline summary"), _final_chunk(model, "stop")]
            for chunk in chunks:
                line = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
                handler.wfile.write(line)
                handler.wfile.flush()
            handler.wfile.write(b"data: [DONE]\n\n")
            handler.wfile.flush()
            return

        if tool_call is not None:
            message: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call_baseline_{self._main_index}",
                        "type": "function",
                        "function": {
                            "name": tool_call.name,
                            "arguments": json.dumps(tool_call.arguments, ensure_ascii=False),
                        },
                    }
                ],
            }
            finish_reason = "tool_calls"
        else:
            message = {
                "role": "assistant",
                "content": self._final_text if is_agent_call else "baseline summary",
            }
            finish_reason = "stop"
        payload = {
            "id": "chatcmpl-baseline-probe",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": _usage(),
        }
        data = json.dumps(payload, ensure_ascii=False).encode()
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)


# --------------------------------------------------------------------------------------
# PG 观测
# --------------------------------------------------------------------------------------


async def _connect(dsn: str) -> asyncpg.Connection:
    return await asyncpg.connect(dsn, timeout=10)


async def _pg_snapshot(admin_dsn: str, db_name: str) -> dict[str, Any]:
    connection = await _connect(admin_dsn)
    try:
        oid = await connection.fetchval("SELECT oid FROM pg_database WHERE datname = $1", db_name)
        if oid is None:
            raise RuntimeError(f"database not found: {db_name}")
        stats = await connection.fetch(
            "SELECT queryid, query, calls, total_exec_time, rows, shared_blks_hit, "
            "shared_blks_read, shared_blks_dirtied, shared_blks_written, wal_bytes, "
            "blk_read_time, blk_write_time "
            "FROM pg_stat_statements WHERE dbid = $1",
            oid,
        )
        counters = await connection.fetchrow(
            "SELECT xact_commit, xact_rollback, tup_returned, tup_fetched, tup_inserted, "
            "tup_updated, tup_deleted, blks_read, blks_hit, temp_bytes, deadlocks, "
            "blk_read_time, blk_write_time "
            "FROM pg_stat_database WHERE datname = $1",
            db_name,
        )
        wal = await connection.fetchrow(
            "SELECT wal_records, wal_fpi, wal_bytes, wal_buffers_full, wal_write, "
            "wal_sync, wal_write_time, wal_sync_time FROM pg_stat_wal"
        )
        bgwriter = await connection.fetchrow(
            "SELECT checkpoints_timed, checkpoints_req, checkpoint_write_time, "
            "checkpoint_sync_time, buffers_checkpoint, buffers_clean, maxwritten_clean, "
            "buffers_backend, buffers_backend_fsync, buffers_alloc FROM pg_stat_bgwriter"
        )
        server_version = str(await connection.fetchval("SELECT current_setting('server_version')"))
        block_size = int(await connection.fetchval("SELECT current_setting('block_size')::bigint"))
    finally:
        await connection.close()
    return {
        "at": time.monotonic(),
        "server_version": server_version,
        "block_size": block_size,
        "statements": {
            str(row["queryid"]): {
                "query": str(row["query"]),
                "calls": int(row["calls"]),
                "total_exec_ms": float(row["total_exec_time"]),
                "rows": int(row["rows"]),
                "shared_blks_hit": int(row["shared_blks_hit"]),
                "shared_blks_read": int(row["shared_blks_read"]),
                "shared_blks_dirtied": int(row["shared_blks_dirtied"]),
                "shared_blks_written": int(row["shared_blks_written"]),
                "wal_bytes": int(row["wal_bytes"]),
                "blk_read_time": float(row["blk_read_time"]),
                "blk_write_time": float(row["blk_write_time"]),
            }
            for row in stats
        },
        "counters": {
            key: (float(counters[key]) if "time" in key else int(counters[key]))
            for key in counters.keys()
        },
        "instance_counters": {
            **{f"wal.{key}": int(wal[key]) for key in wal.keys()},
            **{f"bgwriter.{key}": int(bgwriter[key]) for key in bgwriter.keys()},
        },
    }


def pg_snapshot(admin_dsn: str, db_name: str) -> dict[str, Any]:
    return run_async(lambda: _pg_snapshot(admin_dsn, db_name))


def _activity_sql() -> str:
    return (
        "SELECT count(*) FILTER (WHERE state = 'active') AS active, "
        "count(*) FILTER (WHERE state = 'idle in transaction') AS idle_in_tx, "
        "coalesce(max(EXTRACT(EPOCH FROM (now() - xact_start))) FILTER ("
        "WHERE state IN ('active', 'idle in transaction') AND xact_start IS NOT NULL), 0) AS max_xact_age, "
        "coalesce(max(EXTRACT(EPOCH FROM (now() - xact_start))) FILTER ("
        "WHERE state = 'idle in transaction' AND xact_start IS NOT NULL), 0) AS max_idle_tx_age, "
        "coalesce(max(EXTRACT(EPOCH FROM (now() - query_start))) FILTER ("
        "WHERE state = 'active' AND query_start IS NOT NULL), 0) AS max_query_age, "
        "coalesce(count(*) FILTER (WHERE wait_event_type = 'Lock'), 0) AS lock_waiting "
        "FROM pg_stat_activity WHERE datname = $1"
    )


class RunMonitor(threading.Thread):
    """独立线程：活动/事务年龄采样 + 每秒轮询 Run 终态（查询带 marker 排除出统计）。"""

    def __init__(
        self,
        *,
        admin_dsn: str,
        target_dsn: str,
        db_name: str,
        poll_interval_sec: float = 1.0,
        activity_interval_sec: float = 0.5,
    ) -> None:
        super().__init__(name="baseline-run-monitor", daemon=True)
        self._admin_dsn = admin_dsn
        self._target_dsn = target_dsn
        self._db_name = db_name
        self._poll_interval_sec = poll_interval_sec
        self._activity_interval_sec = activity_interval_sec
        self._stop_event = threading.Event()
        self._run_id: uuid.UUID | None = None
        self._run_id_ready = threading.Event()
        self.terminal_event = threading.Event()
        self.terminal_status: str | None = None
        self.terminal_at: float | None = None
        self.poll_count = 0
        self.samples = 0
        self.max_active = 0
        self.max_idle_in_tx = 0
        self.max_xact_age_sec = 0.0
        self.max_idle_tx_age_sec = 0.0
        self.max_query_age_sec = 0.0
        self.max_lock_waiting = 0
        self.longest_tx: dict[str, Any] | None = None
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None

    def set_run_id(self, run_id: uuid.UUID) -> None:
        self._run_id = run_id
        self._run_id_ready.set()

    def stop(self) -> None:
        self._stop_event.set()

    def start(self) -> None:
        super().start()
        if not self._ready.wait(timeout=15):
            raise RuntimeError("monitor thread failed to start")

    def run(self) -> None:
        try:
            asyncio.run(self._main())
        except BaseException as exc:  # noqa: BLE001 - cross-thread surface
            self._startup_error = exc

    async def _main(self) -> None:
        admin = await _connect(self._admin_dsn)
        target = await _connect(self._target_dsn)
        self._ready.set()
        last_activity = 0.0
        last_poll = 0.0
        try:
            while not self._stop_event.is_set():
                now = time.monotonic()
                if now - last_activity >= self._activity_interval_sec:
                    row = await admin.fetchrow(_activity_sql(), self._db_name)
                    self.samples += 1
                    active = int(row["active"] or 0)
                    idle_tx = int(row["idle_in_tx"] or 0)
                    xact_age = float(row["max_xact_age"] or 0)
                    idle_tx_age = float(row["max_idle_tx_age"] or 0)
                    query_age = float(row["max_query_age"] or 0)
                    lock_waiting = int(row["lock_waiting"] or 0)
                    self.max_active = max(self.max_active, active)
                    self.max_idle_in_tx = max(self.max_idle_in_tx, idle_tx)
                    self.max_xact_age_sec = max(self.max_xact_age_sec, xact_age)
                    self.max_idle_tx_age_sec = max(self.max_idle_tx_age_sec, idle_tx_age)
                    self.max_query_age_sec = max(self.max_query_age_sec, query_age)
                    self.max_lock_waiting = max(self.max_lock_waiting, lock_waiting)
                    if xact_age > 0 and (
                        self.longest_tx is None
                        or xact_age > float(self.longest_tx.get("age_sec", 0))
                    ):
                        longest = await admin.fetchrow(
                            "SELECT state, query, pid FROM pg_stat_activity WHERE datname = $1 "
                            "AND xact_start IS NOT NULL AND state IN ('active', 'idle in transaction') "
                            "ORDER BY xact_start LIMIT 1",
                            self._db_name,
                        )
                        if longest is not None:
                            self.longest_tx = {
                                "age_sec": xact_age,
                                "state": str(longest["state"]),
                                "query": str(longest["query"] or "")[:300],
                            }
                    last_activity = now
                if (
                    self._run_id is not None
                    and not self.terminal_event.is_set()
                    and now - last_poll >= self._poll_interval_sec
                ):
                    status = await target.fetchval(
                        f"{MONITOR_MARKER} SELECT status::text FROM runtime.run_record WHERE id = $1",
                        self._run_id,
                    )
                    self.poll_count += 1
                    if status in TERMINAL_STATUSES:
                        self.terminal_status = str(status)
                        self.terminal_at = time.monotonic()
                        self.terminal_event.set()
                    last_poll = now
                await asyncio.sleep(0.1)
        finally:
            await admin.close()
            await target.close()

    @property
    def startup_error(self) -> BaseException | None:
        return self._startup_error


# --------------------------------------------------------------------------------------
# 工具调用序列（复刻线上 194 模型 / 193 工具形态）
# --------------------------------------------------------------------------------------


def build_tool_sequence(
    *,
    skill_key: str,
    draft_id: str,
    draft_key: str,
    tool_count: int | None = None,
    long_draft_sec: int = 0,
    mcp_key: str | None = None,
) -> list[ScriptedCall]:
    """线上工具分布：read 6 + search 10 + skill_draft 1 + execute(ws 80/draft 94/skill 2)。"""
    calls: list[ScriptedCall] = []
    if mcp_key is not None:
        calls.append(ScriptedCall(
            "execute_workspace", "execute",
            {"target": "workspace", "command": "printf 'artifact body' > report.txt"},
        ))
        for index in range(8):
            calls.append(ScriptedCall(
                "mcp_probe", f"mcp::{mcp_key}::probe_tool_1", {"query": f"egress-{index}"},
            ))
        for index in range(4):
            calls.append(ScriptedCall(
                "write_artifact", "write_artifact",
                {"content": f"artifact {index}", "filename": f"note-{index}.md"},
            ))
        for _ in range(2):
            calls.append(ScriptedCall(
                "deliver_artifact", "deliver_artifact", {"path": "report.txt"},
            ))
        return calls
    for _ in range(6):
        calls.append(
            ScriptedCall(
                "execute_skill_resource_read",
                "read_skill_resource",
                {"skill_key": skill_key, "path": "SKILL.md"},
            )
        )
    for _ in range(10):
        calls.append(
            ScriptedCall(
                "execute_skill_resource_search",
                "search_skill_resource",
                {"skill_key": skill_key, "path": "scripts/main.py", "query": "sleep"},
            )
        )
    calls.append(
        ScriptedCall("skill_draft_status", "skill_draft", {"action": "status", "key": draft_key})
    )
    # 线上 193 次工具 = execute 174 + 资源 16 + skill_draft 1 + deliver_artifact 2；
    # 这里不含 deliver_artifact（依赖外部投递路由），多出的 2 次按 workspace 计。
    tail: list[ScriptedCall] = []
    for _ in range(10):
        tail.append(
            ScriptedCall(
                "execute_workspace",
                "execute",
                {"target": "workspace", "command": "true"},
            )
        )
    ws_left, draft_left = 70, 94
    ws_done = draft_done = 0
    first_draft = True
    while ws_left or draft_left:
        take_ws = bool(ws_left) and (
            not draft_left
            or (ws_done + 1) / 80 <= (draft_done + 1) / 94
        )
        if take_ws:
            tail.append(
                ScriptedCall(
                    "execute_workspace",
                    "execute",
                    {"target": "workspace", "command": "true"},
                )
            )
            ws_done += 1
            ws_left -= 1
        else:
            if first_draft and long_draft_sec > 0:
                command = f"sleep {long_draft_sec}"
            else:
                command = "printf ok > marker.txt" if first_draft else "true"
            first_draft = False
            tail.append(
                ScriptedCall(
                    "execute_draft",
                    "execute",
                    {"target": "draft", "draft_id": draft_id, "command": command},
                )
            )
            draft_done += 1
            draft_left -= 1
    # 两次 SYNC Skill 执行插在尾部之前（保持总顺序稳定）。
    tail.insert(40, ScriptedCall("execute_skill_a", "execute", {
        "target": "skill", "skill_key": skill_key, "input": {"sleep_sec": 0},
    }))
    tail.insert(120, ScriptedCall("execute_skill_b", "execute", {
        "target": "skill", "skill_key": skill_key, "input": {"sleep_sec": 0},
    }))
    calls.extend(tail)
    if tool_count is not None:
        if tool_count < 1:
            raise ValueError("tool_count must be positive")
        return calls[:tool_count]
    if len(calls) != 193:
        raise AssertionError(f"tool sequence must be 193, got {len(calls)}")
    return calls


# --------------------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------------------


def _scrape_metrics(url: str) -> str:
    response = httpx.get(f"{url}/metrics", timeout=10.0, trust_env=False)
    response.raise_for_status()
    return response.text


def _metrics_values(text: str) -> dict[str, float]:
    samples = parse_prometheus_text(text, source="runtime/metrics")
    values: dict[str, float] = {}
    for sample in samples:
        key = sample.key
        values[key] = values.get(key, 0.0) + sample.value
    return values


# --------------------------------------------------------------------------------------
# 磁盘 / Redis 观测（本地隔离栈；容器级 cgroup + 宿主 iostat + Redis INFO）
# --------------------------------------------------------------------------------------


def _numeric(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _redis_snapshot(redis_url: str) -> dict[str, Any]:
    client = redis_sync.from_url(redis_url, socket_timeout=5.0, decode_responses=True)
    try:
        info = client.info()
        commands_raw = client.info("commandstats")
        commands: dict[str, dict[str, float]] = {}
        for key, raw in commands_raw.items():
            if not key.startswith("cmdstat_") or not isinstance(raw, dict):
                continue
            name = key[len("cmdstat_") :]
            parsed = {k: _numeric(v) for k, v in raw.items()}
            commands[name] = {k: v for k, v in parsed.items() if v is not None}
        latency: dict[str, dict[str, float]] = {}
        try:
            for key, raw in client.info("latencystats").items():
                if key.startswith("latency_percentiles_usec_") and isinstance(raw, dict):
                    name = key[len("latency_percentiles_usec_") :]
                    parsed = {k: _numeric(v) for k, v in raw.items()}
                    latency[name] = {k: v for k, v in parsed.items() if v is not None}
        except Exception:  # noqa: BLE001 - Redis < 7 没有 latencystats，缺失不伪装
            latency = {}
        fields: dict[str, float] = {}
        meta: dict[str, str] = {}
        for key, value in info.items():
            number = _numeric(value)
            if number is not None:
                fields[str(key)] = number
            elif key in {"redis_version", "os", "arch_bits", "role"} and value is not None:
                meta[str(key)] = str(value)
        config: dict[str, str] = {}
        for param in ("appendonly", "appendfsync", "save", "maxmemory-policy"):
            try:
                config.update({str(k): str(v) for k, v in client.config_get(param).items()})
            except Exception:  # noqa: BLE001 - 受管 Redis 可能禁用 CONFIG
                pass
        dbsize = int(client.dbsize())
    finally:
        client.close()
    return {
        "at": time.monotonic(),
        "fields": fields,
        "meta": meta,
        "config": config,
        "dbsize": dbsize,
        "commands": commands,
        "latency_usec": latency,
    }


def _redis_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    fields = {
        key: after["fields"].get(key, 0.0) - before["fields"].get(key, 0.0)
        for key in set(before["fields"]) | set(after["fields"])
        if key in {
            "total_commands_processed",
            "total_net_input_bytes",
            "total_net_output_bytes",
            "total_connections_received",
            "keyspace_hits",
            "keyspace_misses",
            "expired_keys",
            "evicted_keys",
            "rejected_connections",
            "sync_full",
            "sync_partial_ok",
            "sync_partial_err",
            "used_cpu_sys",
            "used_cpu_user",
            "used_cpu_sys_children",
            "used_cpu_user_children",
            "aof_current_size",
            "aof_base_size",
            "aof_rewrites",
            "rdb_saves",
            "rdb_changes_since_last_save",
            "latest_fork_usec",
            "used_memory",
            "used_memory_rss",
            "used_memory_peak",
        }
    }
    commands: dict[str, dict[str, float]] = {}
    for name in set(before["commands"]) | set(after["commands"]):
        b = before["commands"].get(name, {})
        a = after["commands"].get(name, {})
        delta_calls = a.get("calls", 0.0) - b.get("calls", 0.0)
        delta_usec = a.get("usec", 0.0) - b.get("usec", 0.0)
        if delta_calls == 0 and delta_usec == 0:
            continue
        commands[name] = {
            "calls": delta_calls,
            "usec": delta_usec,
            "rejected_calls": a.get("rejected_calls", 0.0) - b.get("rejected_calls", 0.0),
            "failed_calls": a.get("failed_calls", 0.0) - b.get("failed_calls", 0.0),
        }
    return {"fields": fields, "commands": commands}


def _redis_window(
    run_before: dict[str, Any],
    run_after: dict[str, Any],
    idle_before: dict[str, Any],
    idle_after: dict[str, Any],
    idle_sec: float,
    elapsed_sec: float,
) -> dict[str, Any]:
    raw = _redis_delta(run_before, run_after)
    idle = _redis_delta(idle_before, idle_after)
    factor = elapsed_sec / idle_sec if idle_sec > 0 else 0.0
    net_fields = {
        key: value - idle["fields"].get(key, 0.0) * factor
        for key, value in raw["fields"].items()
    }
    idle_factor = factor
    net_commands: dict[str, dict[str, float]] = {}
    for name, stats in raw["commands"].items():
        idle_stats = idle["commands"].get(name, {})
        calls = stats["calls"] - idle_stats.get("calls", 0.0) * idle_factor
        usec = stats["usec"] - idle_stats.get("usec", 0.0) * idle_factor
        if calls <= 0.01 and usec <= 0.01:
            continue
        net_commands[name] = {
            "calls": round(calls, 2),
            "usec": round(usec, 2),
            "avg_usec": round(usec / calls, 3) if calls > 0 else 0.0,
        }
    net_commands = dict(
        sorted(net_commands.items(), key=lambda item: (-item[1]["calls"], item[0]))[:60]
    )
    cpu_sys_ms = net_fields.get("used_cpu_sys", 0.0) * 1000.0
    cpu_user_ms = net_fields.get("used_cpu_user", 0.0) * 1000.0
    result = {
        "elapsed_sec": round(elapsed_sec, 3),
        "total_commands_processed_raw": int(round(raw["fields"].get("total_commands_processed", 0.0))),
        "total_commands_processed_net": round(
            net_fields.get("total_commands_processed", 0.0), 1
        ),
        "commands_net_total_partial": round(
            sum(item["calls"] for item in net_commands.values()), 1
        ),
        "net_input_bytes_net": round(net_fields.get("total_net_input_bytes", 0.0), 1),
        "net_output_bytes_net": round(net_fields.get("total_net_output_bytes", 0.0), 1),
        "cpu_user_ms_net": round(cpu_user_ms, 3),
        "cpu_sys_ms_net": round(cpu_sys_ms, 3),
        "cpu_total_ms_net": round(cpu_user_ms + cpu_sys_ms, 3),
        "children_cpu_ms_net": round(
            (
                net_fields.get("used_cpu_sys_children", 0.0)
                + net_fields.get("used_cpu_user_children", 0.0)
            )
            * 1000.0,
            3,
        ),
        "keyspace_hits_net": round(net_fields.get("keyspace_hits", 0.0), 1),
        "keyspace_misses_net": round(net_fields.get("keyspace_misses", 0.0), 1),
        "expired_keys_raw": int(round(raw["fields"].get("expired_keys", 0.0))),
        "evicted_keys_raw": int(round(raw["fields"].get("evicted_keys", 0.0))),
        "rejected_connections_raw": int(round(raw["fields"].get("rejected_connections", 0.0))),
        "sync_full_raw": int(round(raw["fields"].get("sync_full", 0.0))),
        "aof_current_size_delta_raw": int(round(raw["fields"].get("aof_current_size", 0.0))),
        "aof_current_size_delta_net": round(
            net_fields.get("aof_current_size", 0.0), 1
        ),
        "rdb_saves_delta_raw": int(round(raw["fields"].get("rdb_saves", 0.0))),
        "aof_rewrites_delta_raw": int(round(raw["fields"].get("aof_rewrites", 0.0))),
        "used_memory_start": int(run_before["fields"].get("used_memory", 0.0)),
        "used_memory_end": int(run_after["fields"].get("used_memory", 0.0)),
        "used_memory_peak_end": int(run_after["fields"].get("used_memory_peak", 0.0)),
        "used_memory_rss_end": int(run_after["fields"].get("used_memory_rss", 0.0)),
        "maxmemory_end": int(run_after["fields"].get("maxmemory", 0.0)),
        "connected_clients_end": int(run_after["fields"].get("connected_clients", 0.0)),
        "dbsize_start": int(run_before["dbsize"]),
        "dbsize_end": int(run_after["dbsize"]),
        "rdb_changes_since_last_save_end": int(
            run_after["fields"].get("rdb_changes_since_last_save", 0.0)
        ),
        "commands_net": net_commands,
    }
    return {
        "idle": {
            "sec": round(idle_sec, 3),
            "total_commands_processed": int(
                round(idle["fields"].get("total_commands_processed", 0.0))
            ),
            "aof_current_size_delta": int(round(idle["fields"].get("aof_current_size", 0.0))),
            "used_cpu_ms": round(
                (
                    idle["fields"].get("used_cpu_sys", 0.0)
                    + idle["fields"].get("used_cpu_user", 0.0)
                )
                * 1000.0,
                3,
            ),
        },
        "run": result,
        "config": {"meta": run_after["meta"], "redis_config": run_after["config"]},
        "latency_after_usec": {
            name: values
            for name, values in run_after["latency_usec"].items()
            if name in {"eval", "evalsha", "get", "set", "hget", "xadd", "xread", "xreadgroup", "del", "expire", "pexpire", "zadd"}
            or name in net_commands
        },
    }


def _container_by_port(port: int) -> str | None:
    try:
        completed = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    for line in completed.stdout.splitlines():
        name, _, ports = line.partition("\t")
        if f":{port}->" in ports:
            return name.strip() or None
    return None


def _container_io_snapshot(name: str | None) -> dict[str, Any]:
    if not name:
        return {"error": "container not found"}
    try:
        completed = subprocess.run(
            ["docker", "exec", name, "sh", "-c", "cat /sys/fs/cgroup/io.stat"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    if completed.returncode != 0:
        return {"error": completed.stderr.strip()[:300] or f"exit {completed.returncode}"}
    totals = {"rbytes": 0, "wbytes": 0, "rios": 0, "wios": 0, "dbytes": 0, "dios": 0}
    for line in completed.stdout.splitlines():
        for token in line.split():
            if "=" not in token:
                continue
            key, raw = token.split("=", 1)
            if key in totals:
                try:
                    totals[key] += int(raw)
                except ValueError:
                    pass
    return totals


def _delta_counters(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in set(before) | set(after):
        if key == "error" or not isinstance(before.get(key, 0), (int, float)) or not isinstance(after.get(key, 0), (int, float)):
            continue
        result[key] = after.get(key, 0) - before.get(key, 0)
    if "error" in after:
        result["error"] = after["error"]
    return result


class HostDiskMonitor(threading.Thread):
    """采样宿主 iostat（macOS/普通 Linux 输出差异时显式记 error，不伪造 0）。"""

    def __init__(self) -> None:
        super().__init__(name="baseline-host-disk", daemon=True)
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen[str] | None = None
        self._samples: list[tuple[float, dict[str, dict[str, float]]]] = []
        self.error: str | None = None
        self._lock = threading.Lock()

    def run(self) -> None:
        try:
            self._proc = subprocess.Popen(
                ["iostat", "-d", "-w", "1"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            assert self._proc.stdout is not None
            started = time.monotonic()
            disks: list[str] | None = None
            while not self._stop_event.is_set():
                line = self._proc.stdout.readline()
                if not line:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                tokens = stripped.split()
                if all(token.startswith("disk") for token in tokens):
                    disks = tokens
                    continue
                if disks is None or time.monotonic() - started < 0.8:
                    continue  # 第一行是启动时的瞬时/历史值，跳过
                try:
                    values = [float(token) for token in tokens]
                except ValueError:
                    continue
                if len(values) != len(disks) * 3:
                    continue
                sample: dict[str, dict[str, float]] = {}
                for index, disk in enumerate(disks):
                    kb_per_t, tps, mb_per_sec = values[index * 3 : index * 3 + 3]
                    sample[disk] = {
                        "kb_per_transfer": kb_per_t,
                        "tps": tps,
                        "mb_per_sec": mb_per_sec,
                    }
                with self._lock:
                    self._samples.append((time.monotonic(), sample))
        except Exception as exc:  # noqa: BLE001 - 采样失败可见但不影响主基线
            self.error = f"{type(exc).__name__}: {exc}"

    def stop(self) -> None:
        self._stop_event.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
        self.join(timeout=5.0)
        if proc is not None and proc.poll() is None:
            proc.kill()

    def summary(self, start: float, end: float) -> dict[str, Any]:
        with self._lock:
            samples = [(at, sample) for at, sample in self._samples if start <= at <= end]
        grouped: dict[str, list[dict[str, float]]] = {}
        for _, sample in samples:
            for disk, values in sample.items():
                grouped.setdefault(disk, []).append(values)
        result: dict[str, Any] = {
            "window_sec": round(end - start, 3),
            "samples": len(samples),
        }
        for disk, values in sorted(grouped.items()):
            result[disk] = {
                "avg_tps": round(sum(v["tps"] for v in values) / len(values), 2),
                "avg_mb_per_sec": round(sum(v["mb_per_sec"] for v in values) / len(values), 3),
                "max_mb_per_sec": round(max(v["mb_per_sec"] for v in values), 3),
            }
        if self.error:
            result["error"] = self.error
        return result


def _seed_draft(stack: CapacityStack, seeded: SeededDelivery, draft_key: str) -> str:
    console_url = stack.instance("console-platform").url
    headers = {"X-Internal-Service": stack.internal_token}
    body = {
        "tenant_id": stack.tenant_id,
        "owner_user_id": str(seeded.user_id),
        "agent_id": str(seeded.agent_id),
        "key": draft_key,
    }
    with httpx.Client(timeout=30.0, trust_env=False) as client:
        response = client.post(f"{console_url}/internal/skills/drafts", json=body, headers=headers)
        response.raise_for_status()
        created = response.json()["data"]
        draft_id = str(created.get("id") or created.get("draft_id"))
        revision = int(created["revision"])
        write = client.put(
            f"{console_url}/internal/skills/drafts/{draft_id}/files",
            json={
                **body,
                "path": "SKILL.md",
                "content": "---\nname: baseline-draft\ndescription: baseline draft\n---\n\nbaseline\n",
                "expected_revision": revision,
            },
            headers=headers,
        )
        write.raise_for_status()
    return draft_id


def _start_mcp_probe() -> tuple[str, Any]:
    import uvicorn

    from tests.e2e.mcp_probe_app import app as mcp_app

    config = uvicorn.Config(mcp_app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("mcp probe failed to start")
    port = server.servers[0].sockets[0].getsockname()[1]
    return f"http://127.0.0.1:{port}", server


def _stop_mcp_probe(server: Any) -> None:
    server.should_exit = True


def _seed_mcp(
    database_url: str, *, tenant_id: str, agent_id: uuid.UUID, mcp_url: str
) -> str:
    from muad_console_platform.infrastructure.models.mcp import AgentMcpBinding, McpServer
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    key = f"baseline-mcp-{uuid.uuid4().hex[:8]}"
    secret = f"baseline-mcp-secret-{uuid.uuid4().hex[:8]}"

    async def seed() -> None:
        engine = create_async_engine(database_url)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                mcp = McpServer(
                    tenant_id=tenant_id,
                    key=key,
                    name="Baseline MCP",
                    endpoint=f"{mcp_url}/mcp",
                    auth_secret=secret,
                    user_scope="ALL",
                    enabled=True,
                    connection_status="CONNECTED",
                    tool_catalog_json=[
                        {
                            "name": "probe_tool_1",
                            "description": "Probe tool 1",
                            "input_schema": {
                                "type": "object",
                                "properties": {"query": {"type": "string"}},
                                "required": ["query"],
                            },
                            "effect": "READ",
                        }
                    ],
                    tool_catalog_hash="sha256:" + "b" * 64,
                    tool_catalog_revision=1,
                )
                session.add(mcp)
                await session.flush()
                session.add(AgentMcpBinding(agent_id=agent_id, mcp_server_id=mcp.id))
                await session.commit()
        finally:
            await engine.dispose()

    run_async(seed)
    return key


def _seed_platform_settings() -> dict[str, Any]:
    return {
        "agent": {"max_turns": 300, "max_tool_calls": 300, "deadline_ms": 3_600_000},
        "model_pool": {"dispatch_epoch_sec": 3600},
        "capacity": {"model_wait_timeout_sec": 30},
    }


def _event_counts(database_url: str, run_id: uuid.UUID) -> dict[str, int]:
    rows = db_rows(
        database_url,
        "SELECT event_type, count(*) AS total FROM runtime.canonical_event "
        "WHERE run_id = $1 GROUP BY event_type ORDER BY event_type",
        run_id,
    )
    return {str(row["event_type"]): int(row["total"]) for row in rows}


def _audit_counts(database_url: str, run_id: uuid.UUID, tenant_id: str) -> dict[str, int]:
    model = db_scalar(
        database_url,
        "SELECT count(*) FROM runtime.model_invocation_audit WHERE run_id = $1",
        run_id,
    )
    tools = db_scalar(
        database_url,
        "SELECT count(*) FROM runtime.tool_call_audit WHERE run_id = $1",
        run_id,
    )
    egress = db_scalar(
        database_url,
        "SELECT count(*) FROM runtime.egress_audit WHERE run_id = $1",
        run_id,
    )
    return {
        "model_invocation_audit": int(model or 0),
        "tool_call_audit": int(tools or 0),
        "egress_audit": int(egress or 0),
    }


def _summary_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "query": row["query"][:500],
        "net_calls": round(row["net_calls"], 1),
        "net_exec_ms": round(row["net_exec_ms"], 1),
        "net_blks_read": round(row["net_blks_read"], 1),
        "net_blks_hit": round(row["net_blks_hit"], 1),
        "net_wal_bytes": round(row["net_wal_bytes"], 1),
    }



# --------------------------------------------------------------------------------------
# 基线 schema、采集补充与性能门禁比较器
# --------------------------------------------------------------------------------------

_REQUIRED_DOCUMENT_KEYS = (
    "schema_version", "scenario", "scenario_mode", "captured_at", "environment",
    "profile", "run", "idle_window", "run_window", "stage_breakdown", "io_summary",
    "evidence_metrics", "disk_io", "redis", "runtime_metrics_deltas",
    "unit_metrics_deltas", "db_metrics_by_unit", "cleanup",
)
_REQUIRED_RUN_KEYS = ("status", "wall_sec", "events_total", "events_by_type", "audits", "probe_stats")
_REQUIRED_PROFILE_KEYS = ("tool_calls_planned", "model_calls_planned", "tool_mix")
_REQUIRED_ENVIRONMENT_KEYS = ("pg_version", "pg_block_size", "redis_version", "redis_role")
_REQUIRED_RUN_WINDOW_KEYS = (
    "xact_commit_net", "xact_rollback_net", "statement_calls_net",
    "statement_wal_bytes_net", "counter_deltas_net", "instance_counters_net",
)
_REQUIRED_REDIS_RUN_KEYS = (
    "total_commands_processed_net", "commands_net", "cpu_total_ms_net", "used_memory_end",
)
_REQUIRED_IO_COMPONENTS = (
    "sql_calls", "transactions", "buffer_io_bytes", "wal_bytes", "temp_bytes",
)
_REQUIRED_EVIDENCE_KEYS = (
    "total_bytes", "heap_bytes", "indexes", "rows_by_state", "hot",
    "statement_calls", "statement_wal_bytes", "statement_exec_ms",
)
_REQUIRED_REDIS_CONTROL_KEYS = ("per_master", "combined", "hottest_master", "steady_memory")

_STAGE_METRIC = re.compile(r'^db_(statements|transactions)_total\{.*stage="([^"]+)".*\}$')


def stage_breakdown(metrics_deltas: Mapping[str, float]) -> dict[str, dict[str, float]]:
    stages: dict[str, dict[str, float]] = {}
    for key, value in metrics_deltas.items():
        match = _STAGE_METRIC.match(key)
        if match is None:
            continue
        kind = "statements" if match.group(1) == "statements" else "transactions"
        bucket = stages.setdefault(match.group(2), {"statements": 0.0, "transactions": 0.0})
        bucket[kind] += float(value)
    return {
        stage: {name: round(amount, 1) for name, amount in values.items()}
        for stage, values in sorted(stages.items())
    }


def logical_io_summary(run_window: Mapping[str, Any], *, block_size: int) -> dict[str, Any]:
    counters = run_window.get("counter_deltas_net", {})
    instance = run_window.get("instance_counters_net", {})
    blks_hit = max(0.0, float(counters.get("blks_hit", 0.0)))
    blks_read = max(0.0, float(counters.get("blks_read", 0.0)))
    temp_bytes = max(0.0, float(counters.get("temp_bytes", 0.0)))
    wal_bytes = max(
        0.0,
        float(instance.get("wal.wal_bytes", run_window.get("statement_wal_bytes_net", 0.0))),
    )
    buffer_bytes = (blks_hit + blks_read) * int(block_size)
    sql_calls = float(run_window.get("statement_calls_net", 0.0))
    transactions = float(run_window.get("xact_commit_net", 0.0)) + float(
        run_window.get("xact_rollback_net", 0.0)
    )
    return {
        "logical_io_bytes": round(buffer_bytes + temp_bytes + wal_bytes, 1),
        "components": {
            "sql_calls": round(sql_calls, 1),
            "transactions": round(transactions, 1),
            "buffer_io_bytes": round(buffer_bytes, 1),
            "wal_bytes": round(wal_bytes, 1),
            "temp_bytes": round(temp_bytes, 1),
        },
    }


def physical_io_summary(
    host_iostat: Mapping[str, Any],
    postgres_container: Mapping[str, Any],
    redis_container: Mapping[str, Any],
) -> dict[str, Any]:
    entries = {
        "host_iostat": dict(host_iostat),
        "postgres_container": dict(postgres_container),
        "redis_container": dict(redis_container),
    }
    missing = {
        name: str(entry.get("error"))
        for name, entry in entries.items()
        if entry.get("error")
    }
    if not missing:
        status = "available"
    elif len(missing) == len(entries):
        status = "unavailable"
    else:
        status = "partial"
    return {"status": status, "entries": entries, "missing_reasons": missing}


def _latency_payload(summary: Any) -> dict[str, float]:
    return {
        "count": summary.count,
        "p50_us": round(summary.p50, 3),
        "p95_us": round(summary.p95, 3),
        "p99_us": round(summary.p99, 3),
        "max_us": round(summary.maximum, 3),
    }


def _per_master_latency(
    latency_us_by_master: Mapping[str, Sequence[float]],
) -> tuple[dict[str, dict[str, float]], list[float]]:
    per_master: dict[str, dict[str, float]] = {}
    all_samples: list[float] = []
    for master, raw_samples in sorted(latency_us_by_master.items()):
        samples = [float(value) for value in raw_samples]
        if not samples or any(not math.isfinite(value) or value < 0 for value in samples):
            raise ValueError(f"Redis master {master} 的延迟样本必须是非空有限非负数")
        per_master[master] = _latency_payload(summarize_latencies(samples))
        all_samples.extend(samples)
    return per_master, all_samples


def redis_control_metrics(
    snapshot: Mapping[str, Any],
    *,
    latency_us_by_master: Mapping[str, Sequence[float]] | None = None,
    tenant_hot_master: str | None = None,
) -> dict[str, Any]:
    fields = snapshot.get("fields", {})
    memory = {
        key: fields[key]
        for key in ("used_memory", "used_memory_peak", "used_memory_rss", "maxmemory")
        if key in fields
    }
    if not latency_us_by_master:
        return {
            "status": "not_collected",
            "reason": "未提供按 master 的完整脚本延迟样本（需 probe/TASK-018 采集）",
            "steady_memory": memory,
            "tenant_hot_master": tenant_hot_master,
        }
    per_master, all_samples = _per_master_latency(latency_us_by_master)
    if tenant_hot_master is not None and tenant_hot_master not in per_master:
        raise ValueError(f"tenant_hot_master 不在按 master 样本中：{tenant_hot_master}")
    hottest = tenant_hot_master or max(
        per_master,
        key=lambda master: (per_master[master]["p99_us"], per_master[master]["count"]),
    )
    return {
        "status": "available",
        "per_master": per_master,
        "combined": _latency_payload(summarize_latencies(all_samples)),
        "hottest_master": hottest,
        "tenant_hot_master": tenant_hot_master,
        "steady_memory": memory,
    }


async def _measure_redis_control_scripts(
    redis_url: str, *, cycles: int = 60
) -> dict[str, Any]:
    """Measure real model-control reserve/renew/settle Lua round trips (isolated Redis)."""
    if importlib.util.find_spec(
        "muad_agent_runtime.infrastructure.model_control_store"
    ) is None:
        return {}
    import redis.asyncio as redis_async
    from muad_agent_runtime.infrastructure.model_control_store import (
        Candidate,
        ModelControlRedisStore,
        ReserveSpec,
    )

    client = redis_async.Redis.from_url(redis_url, decode_responses=True)
    try:
        store = ModelControlRedisStore(client)
        await store.preload_scripts()
        tenant = f"perf-probe-{uuid.uuid4().hex[:12]}"
        owner = f"perf-probe-owner-{uuid.uuid4().hex}"
        acquired = await store.leader_acquire(
            tenant,
            loop_name="model-control-recovery",
            scope="tenant",
            owner=owner,
            ttl_ms=30_000,
        )
        if not acquired.acquired:
            raise RuntimeError("perf probe recovery leader not acquired")
        state = await store.rebuild_begin(
            tenant, recovery_id=f"probe-{uuid.uuid4().hex}", owner=owner
        )
        await store.rebuild_finish(
            tenant, gen=state.gen, recovery_id=state.recovery_id, owner=owner
        )
        candidate = Candidate(
            deployment_id=uuid.uuid4(),
            credential_id=uuid.uuid4(),
            credential_revision=1,
            key_resource_id=uuid.uuid4(),
            quota_group_id=None,
            weight=1,
            enabled=True,
            key_max_inflight=2,
        )
        samples: dict[str, list[float]] = {"reserve": [], "renew": [], "settle": []}
        for _ in range(cycles):
            attempt = uuid.uuid4()
            spec = ReserveSpec(
                call_attempt_id=attempt,
                reservation_id=uuid.uuid4(),
                owner_type="PROBE",
                owner_id=uuid.uuid4(),
                task_actor_user_id=None,
                workload="PROBE",
                model_id=uuid.uuid4(),
                policy_hash="c" * 64,
                lease_owner="perf-probe",
                reserved_tokens=128,
                deadline_at=datetime.now(UTC) + timedelta(minutes=10),
                lease_ttl_ms=60_000,
                candidates=(candidate,),
            )
            started = time.perf_counter_ns()
            grant = await store.reserve(tenant, spec)
            samples["reserve"].append((time.perf_counter_ns() - started) / 1000.0)
            started = time.perf_counter_ns()
            await store.renew(
                tenant,
                call_attempt_id=attempt,
                epoch=grant.epoch,
                lease_owner=spec.lease_owner,
                lease_ttl_ms=60_000,
                reservation_id=grant.routing.reservation_id,
            )
            samples["renew"].append((time.perf_counter_ns() - started) / 1000.0)
            started = time.perf_counter_ns()
            await store.settle(
                tenant,
                call_attempt_id=attempt,
                epoch=grant.epoch,
                lease_owner=spec.lease_owner,
                outcome="NOT_SENT",
                reservation_id=grant.routing.reservation_id,
            )
            samples["settle"].append((time.perf_counter_ns() - started) / 1000.0)
        keys = [key async for key in client.scan_iter(match=f"muad:modelctl:{{{tenant}}}:*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()
    combined = [value for name in ("reserve", "renew", "settle") for value in samples[name]]
    return {
        "latency_us_by_master": {"standalone-6.2.20": combined},
        "tenant_hot_master": None,
        "scripts": {
            name: _latency_payload(summarize_latencies(values))
            for name, values in samples.items()
        },
    }


def load_redis_control_input(path: str | None) -> dict[str, Any]:
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("redis-control-metrics 必须是 JSON object")
    return data


async def _fetch_evidence_metrics(
    admin_dsn: str, statements: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    connection = await _connect(admin_dsn)
    try:
        exists = await connection.fetchval("SELECT to_regclass($1)::text", EVIDENCE_TABLE)
        if exists is None:
            return {
                "status": "not_applicable",
                "reason": "pre-change schema has no runtime.model_call_evidence",
            }
        sizes = await connection.fetchrow(
            "SELECT pg_total_relation_size('runtime.model_call_evidence'::regclass) AS total_bytes, "
            "pg_relation_size('runtime.model_call_evidence'::regclass) AS heap_bytes"
        )
        index_rows = await connection.fetch(
            "SELECT indexname, pg_relation_size(format('%I.%I', schemaname, indexname))::bigint AS bytes "
            "FROM pg_indexes WHERE schemaname = 'runtime' AND tablename = 'model_call_evidence' "
            "ORDER BY indexname"
        )
        state_rows = await connection.fetch(
            "SELECT state::text AS state, count(*)::bigint AS rows "
            "FROM runtime.model_call_evidence GROUP BY state ORDER BY state"
        )
        hot = await connection.fetchrow(
            "SELECT n_tup_ins, n_tup_upd, n_tup_del, n_tup_hot_upd, seq_scan, idx_scan "
            "FROM pg_stat_user_tables WHERE schemaname = 'runtime' AND relname = 'model_call_evidence'"
        )
    finally:
        await connection.close()
    evidence_rows = [
        row for row in statements if "model_call_evidence" in str(row.get("query", ""))
    ]
    return {
        "status": "available",
        "total_bytes": int(sizes["total_bytes"] or 0),
        "heap_bytes": int(sizes["heap_bytes"] or 0),
        "indexes": {str(row["indexname"]): int(row["bytes"] or 0) for row in index_rows},
        "rows_by_state": {str(row["state"]): int(row["rows"]) for row in state_rows},
        "hot": {str(key): int(hot[key] or 0) for key in hot.keys()} if hot else {},
        "statement_calls": round(sum(float(row.get("net_calls", 0.0)) for row in evidence_rows), 1),
        "statement_wal_bytes": round(
            sum(float(row.get("net_wal_bytes", 0.0)) for row in evidence_rows), 1
        ),
        "statement_exec_ms": round(
            sum(float(row.get("net_exec_ms", 0.0)) for row in evidence_rows), 1
        ),
    }


def evidence_metrics(
    admin_dsn: str, statements: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    return run_async(lambda: _fetch_evidence_metrics(admin_dsn, statements))


class BaselineValidationError(ValueError):
    pass


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _section_errors(
    document: Mapping[str, Any], name: str, keys: Sequence[str]
) -> tuple[list[str], Mapping[str, Any] | None]:
    section = document.get(name)
    if not isinstance(section, Mapping):
        return [f"{name} must be mapping"], None
    missing = [f"missing {name}.{key}" for key in keys if key not in section or section[key] is None]
    return missing, (None if missing else section)


def _redis_control_errors(control: Any) -> list[str]:
    if not isinstance(control, Mapping):
        return ["redis.control must be mapping"]
    status = control.get("status")
    if status == "not_collected":
        return [] if str(control.get("reason") or "").strip() else ["redis.control.reason missing"]
    if status != "available":
        return [f"redis.control.status invalid: {status!r}"]
    missing = [
        f"missing redis.control.{key}"
        for key in _REQUIRED_REDIS_CONTROL_KEYS
        if key not in control
    ]
    if missing:
        return missing
    if not isinstance(control["per_master"], Mapping) or not control["per_master"]:
        return ["redis.control.per_master must be non-empty mapping"]
    return []


def _validate_sections(document: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    run_errors, run = _section_errors(document, "run", _REQUIRED_RUN_KEYS)
    errors.extend(run_errors)
    if run is not None:
        if not isinstance(run["status"], str):
            errors.append("run.status must be string")
        wall = run["wall_sec"]
        if not _is_finite_number(wall) or float(wall) <= 0:
            errors.append("run.wall_sec must be positive finite number")
        if not isinstance(run["audits"], Mapping) or not isinstance(run["probe_stats"], Mapping):
            errors.append("run.audits/probe_stats must be mapping")
    profile_errors, profile = _section_errors(document, "profile", _REQUIRED_PROFILE_KEYS)
    errors.extend(profile_errors)
    if profile is not None and not isinstance(profile["tool_mix"], Mapping):
        errors.append("profile.tool_mix must be mapping")
    env_errors, env = _section_errors(document, "environment", _REQUIRED_ENVIRONMENT_KEYS)
    errors.extend(env_errors)
    if env is not None and any(not str(env[key]).strip() for key in _REQUIRED_ENVIRONMENT_KEYS):
        errors.append("environment values must be non-empty")
    return errors


def _validate_collection_sections(document: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    window_errors, window = _section_errors(document, "run_window", _REQUIRED_RUN_WINDOW_KEYS)
    errors.extend(window_errors)
    if window is not None:
        for key in (
            "xact_commit_net",
            "xact_rollback_net",
            "statement_calls_net",
            "statement_wal_bytes_net",
        ):
            if not _is_finite_number(window[key]):
                errors.append(f"run_window.{key} must be finite number")
        if not isinstance(window["counter_deltas_net"], Mapping) or not isinstance(
            window["instance_counters_net"], Mapping
        ):
            errors.append("run_window counter maps must be mappings")
    if not isinstance(document.get("stage_breakdown"), Mapping):
        errors.append("stage_breakdown must be mapping")
    io_summary = document.get("io_summary")
    if not isinstance(io_summary, Mapping):
        errors.append("io_summary must be mapping")
    else:
        logical = io_summary.get("logical")
        if not isinstance(logical, Mapping):
            errors.append("io_summary.logical must be mapping")
        else:
            value = logical.get("logical_io_bytes")
            if not _is_finite_number(value) or float(value) < 0:
                errors.append(
                    "io_summary.logical.logical_io_bytes must be non-negative finite number"
                )
            components = logical.get("components")
            if not isinstance(components, Mapping):
                errors.append("io_summary.logical.components must be mapping")
            else:
                errors.extend(
                    f"missing io_summary.logical.components.{key}"
                    for key in _REQUIRED_IO_COMPONENTS if key not in components
                )
        physical = io_summary.get("physical")
        if (
            not isinstance(physical, Mapping)
            or physical.get("status") not in {"available", "partial", "unavailable"}
        ):
            errors.append("io_summary.physical.status invalid")
    return errors


def baseline_document_errors(document: Any) -> list[str]:
    if not isinstance(document, Mapping):
        return ["baseline artifact must be a mapping"]
    missing = [f"missing document.{key}" for key in _REQUIRED_DOCUMENT_KEYS if key not in document]
    if missing:
        return missing
    errors: list[str] = []
    if document.get("schema_version") != BASELINE_SCHEMA_VERSION:
        errors.append(f"schema_version must be {BASELINE_SCHEMA_VERSION}")
    if not str(document.get("scenario") or "").strip():
        errors.append("scenario must be non-empty string")
    if document.get("scenario_mode") not in SCENARIO_MODES:
        errors.append(f"scenario_mode must be one of {sorted(SCENARIO_MODES)}")
    if not isinstance(document.get("captured_at"), str) or not document["captured_at"]:
        errors.append("captured_at must be non-empty string")
    errors.extend(_validate_sections(document))
    errors.extend(_validate_collection_sections(document))
    evidence = document.get("evidence_metrics")
    if not isinstance(evidence, Mapping):
        errors.append("evidence_metrics must be mapping")
    elif evidence.get("status") == "not_applicable":
        if not str(evidence.get("reason") or "").strip():
            errors.append("evidence_metrics.reason missing")
    elif evidence.get("status") == "available":
        errors.extend(
            f"missing evidence_metrics.{key}"
            for key in _REQUIRED_EVIDENCE_KEYS if key not in evidence
        )
    else:
        errors.append("evidence_metrics.status must be available or not_applicable")
    redis = document.get("redis")
    if not isinstance(redis, Mapping):
        errors.append("redis must be mapping")
    else:
        run_errors, redis_run = _section_errors(redis, "run", _REQUIRED_REDIS_RUN_KEYS)
        errors.extend(run_errors)
        if redis_run is not None and not isinstance(redis_run["commands_net"], Mapping):
            errors.append("redis.run.commands_net must be mapping")
        errors.extend(_redis_control_errors(redis.get("control")))
    for key in (
        "disk_io",
        "runtime_metrics_deltas",
        "unit_metrics_deltas",
        "db_metrics_by_unit",
        "cleanup",
        "idle_window",
    ):
        if not isinstance(document.get(key), Mapping):
            errors.append(f"{key} must be mapping")
    return errors


def validate_baseline_document(document: Any) -> None:
    errors = baseline_document_errors(document)
    if errors:
        raise BaselineValidationError("; ".join(errors))


def _median(values: Sequence[float]) -> float:
    ordered = sorted(float(value) for value in values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _sample_metrics(document: Mapping[str, Any]) -> dict[str, float]:
    run = document["run"]
    logical = document["io_summary"]["logical"]
    components = logical["components"]
    wall = float(run["wall_sec"])
    successful = 1.0 if run["status"] == "COMPLETED" and not run.get("error_code") else 0.0
    audits = sum(
        float(value) for value in run["audits"].values()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    )
    probes = sum(
        float(value) for value in run["probe_stats"].values()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    )
    return {
        "successful": successful,
        "wall_sec": wall,
        "throughput": successful / wall if wall > 0 else 0.0,
        "logical_io_bytes": float(logical["logical_io_bytes"]),
        "sql_calls": float(components["sql_calls"]),
        "transactions": float(components["transactions"]),
        "buffer_io_bytes": float(components["buffer_io_bytes"]),
        "wal_bytes": float(components["wal_bytes"]),
        "temp_bytes": float(components["temp_bytes"]),
        "events_total": float(run["events_total"]),
        "audits_total": audits,
        "probe_calls_total": probes,
    }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _identity_failures(
    baseline_runs: Sequence[Mapping[str, Any]],
    candidate_runs: Sequence[Mapping[str, Any]],
    policy: Mapping[str, Any],
) -> list[str]:
    failures: list[str] = []
    reference = baseline_runs[0]
    if reference["scenario_mode"] != policy["expected_mode"]:
        failures.append(
            f"scenario_mode mismatch: expected {policy['expected_mode']}, got {reference['scenario_mode']}"
        )
    for label, docs in (("baseline", baseline_runs), ("candidate", candidate_runs)):
        for index, document in enumerate(docs):
            for field in ("scenario", "scenario_mode", "environment", "profile"):
                if _canonical(document[field]) != _canonical(reference[field]):
                    failures.append(f"{label}[{index}].{field} differs from baseline identity")
    return failures


def _integrity_failures(
    baseline_runs: Sequence[Mapping[str, Any]],
    candidate_runs: Sequence[Mapping[str, Any]],
) -> list[str]:
    failures: list[str] = []
    for label, docs in (("baseline", baseline_runs), ("candidate", candidate_runs)):
        for index, document in enumerate(docs):
            run = document["run"]
            if run["status"] != "COMPLETED" or run.get("error_code"):
                failures.append(f"{label}[{index}] is not a successful run (status={run['status']})")
    base_metrics = [_sample_metrics(doc) for doc in baseline_runs]
    cand_metrics = [_sample_metrics(doc) for doc in candidate_runs]
    for field in ("events_total", "audits_total", "probe_calls_total"):
        base_median = _median([item[field] for item in base_metrics])
        cand_median = _median([item[field] for item in cand_metrics])
        if cand_median + 1e-9 < base_median:
            failures.append(
                f"cheating/regression: candidate {field} median {cand_median} < baseline {base_median}"
            )
    base_audits = baseline_runs[0]["run"]["audits"]
    cand_audits = candidate_runs[0]["run"]["audits"]
    for name, value in base_audits.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            missing_candidate = cand_audits.get(name, 0)
            if isinstance(missing_candidate, (int, float)) and missing_candidate + 1e-9 < value:
                failures.append(f"cheating/regression: audit {name} count decreased")
    return failures


def _repeated_regression(
    label: str,
    baseline_values: Sequence[float],
    candidate_values: Sequence[float],
    *,
    tolerance: float,
    higher_is_better: bool,
    min_repeats: int,
) -> list[str]:
    base_median = _median(baseline_values)
    cand_median = _median(candidate_values)
    if not math.isfinite(base_median) or base_median == 0:
        return []
    if higher_is_better:
        threshold = base_median * (1.0 - tolerance)
        worse = [value < threshold for value in candidate_values]
        regressed = cand_median < threshold
    else:
        threshold = base_median * (1.0 + tolerance)
        worse = [value > threshold for value in candidate_values]
        regressed = cand_median > threshold
    if regressed:
        direction = "below" if higher_is_better else "above"
        return [
            f"repeatable {label} regression: candidate median {cand_median:.4f} "
            f"{direction} baseline median {base_median:.4f} "
            f"(tolerance={tolerance}, "
            f"worse_repeats={sum(1 for item in worse if item)}/{len(candidate_values)})"
        ]
    return []


def _compare_metric_results(
    base_metrics: Sequence[Mapping[str, float]],
    cand_metrics: Sequence[Mapping[str, float]],
    policy: Mapping[str, Any],
) -> tuple[list[str], list[str], dict[str, float], dict[str, float]]:
    failures: list[str] = []
    metric_names = tuple(base_metrics[0])
    base_medians = {name: _median([item[name] for item in base_metrics]) for name in metric_names}
    cand_medians = {name: _median([item[name] for item in cand_metrics]) for name in metric_names}
    base_io, cand_io = base_medians["logical_io_bytes"], cand_medians["logical_io_bytes"]
    if base_io <= 0:
        failures.append("baseline logical_io_bytes is zero; cannot verify PG IO reduction")
    else:
        reduction = (base_io - cand_io) / base_io
        if reduction < float(policy["min_io_reduction_fraction"]):
            failures.append(
                f"PG logical IO per successful request did not drop enough: "
                f"baseline={base_io:.1f} candidate={cand_io:.1f} reduction={reduction:.2%}"
            )
    min_repeats = int(policy["min_repeats"])
    failures.extend(
        _repeated_regression(
            "latency(wall_sec)",
            [item["wall_sec"] for item in base_metrics],
            [item["wall_sec"] for item in cand_metrics],
            tolerance=float(policy["latency_tolerance_fraction"]),
            higher_is_better=False,
            min_repeats=min_repeats,
        )
    )
    failures.extend(
        _repeated_regression(
            "throughput",
            [item["throughput"] for item in base_metrics],
            [item["throughput"] for item in cand_metrics],
            tolerance=float(policy["throughput_tolerance_fraction"]),
            higher_is_better=True,
            min_repeats=min_repeats,
        )
    )
    near_zero = [
        name for name in metric_names
        if 0 < abs(base_medians[name]) <= float(policy["near_zero_floor"])
    ]
    return failures, near_zero, base_medians, cand_medians


def _comparison_components(
    base_medians: Mapping[str, float], cand_medians: Mapping[str, float]
) -> dict[str, dict[str, float | None]]:
    return {
        name: {
            "baseline_median": round(base_medians[name], 3),
            "candidate_median": round(cand_medians[name], 3),
            "change_pct": round(
                ((cand_medians[name] - base_medians[name]) / base_medians[name]) * 100.0, 3
            ) if base_medians[name] else None,
        }
        for name in base_medians
    }


def _early_failure_report(
    failures: Sequence[str], warnings: Sequence[str], policy: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "passed": False,
        "failures": list(failures),
        "warnings": list(warnings),
        "policy": dict(policy),
    }


def compare_run_artifacts(
    baseline_runs: Sequence[Mapping[str, Any]],
    candidate_runs: Sequence[Mapping[str, Any]],
    *,
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    effective = {**DEFAULT_GATE_POLICY, **dict(policy or {})}
    failures: list[str] = []
    warnings: list[str] = []
    if not baseline_runs or not candidate_runs:
        return _early_failure_report(
            ["baseline and candidate runs must be non-empty"], warnings, effective
        )
    min_repeats = int(effective["min_repeats"])
    if len(baseline_runs) < min_repeats or len(candidate_runs) < min_repeats:
        failures.append(
            f"insufficient repeats: baseline={len(baseline_runs)} "
            f"candidate={len(candidate_runs)} need>={min_repeats}"
        )
    for label, docs in (("baseline", baseline_runs), ("candidate", candidate_runs)):
        for index, document in enumerate(docs):
            failures.extend(f"{label}[{index}]: {item}" for item in baseline_document_errors(document))
    if failures:
        return _early_failure_report(failures, warnings, effective)
    failures.extend(_identity_failures(baseline_runs, candidate_runs, effective))
    failures.extend(_integrity_failures(baseline_runs, candidate_runs))
    if failures:
        return _early_failure_report(failures, warnings, effective)
    base_metrics = [_sample_metrics(doc) for doc in baseline_runs]
    cand_metrics = [_sample_metrics(doc) for doc in candidate_runs]
    metric_failures, near_zero, base_medians, cand_medians = _compare_metric_results(
        base_metrics, cand_metrics, effective
    )
    failures.extend(metric_failures)
    if near_zero:
        warnings.append(f"near_zero metrics (not mechanically failed): {', '.join(near_zero)}")
    return {
        "passed": not failures,
        "failures": failures,
        "warnings": warnings,
        "scenario": baseline_runs[0]["scenario"],
        "scenario_mode": baseline_runs[0]["scenario_mode"],
        "repeats": {"baseline": len(baseline_runs), "candidate": len(candidate_runs)},
        "medians": {"baseline": base_medians, "candidate": cand_medians},
        "components": _comparison_components(base_medians, cand_medians),
        "near_zero_metrics": near_zero,
        "policy": effective,
    }


def ensure_output_writable(path: Path, *, allow_overwrite: bool) -> None:
    if path.exists() and not allow_overwrite:
        raise FileExistsError(
            f"基线文件已存在，拒绝覆盖原始样本：{path}；请输出到新路径或显式 --allow-overwrite"
        )


def run_profile(args: argparse.Namespace) -> dict[str, Any]:
    source_at_collection = source_metadata()
    output_path = Path(args.output).resolve()
    ensure_output_writable(output_path, allow_overwrite=bool(getattr(args, "allow_overwrite", False)))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="muad-baseline-"))
    datastore_name = ""
    stack: CapacityStack | None = None
    probe: ScriptedProbeServer | None = None
    monitor: RunMonitor | None = None
    disk_monitor: HostDiskMonitor | None = None
    mcp_server: Any = None
    mcp_key: str | None = None
    result: dict[str, Any] = {}
    started_at = datetime.now(UTC).isoformat()
    try:
        datastore = create_datastore_handle()
        datastore_name = datastore.name
        stack = CapacityStack(
            root=root,
            profile=None,
            datastore=datastore,
            service_env={
                unit: {
                    "SANDBOX_MODE": "dev-unsafe",
                    "ENV": "dev",
                    "WORKSPACE_ROOT": str(root / "workspaces"),
                }
                for unit in UNITS
            },
        )
        previous_redis_url = os.environ.get("REDIS_URL")
        os.environ["REDIS_URL"] = datastore.redis_url
        try:
            seeded = seed_delivery_control(
                datastore.database_url,
                stack.tenant_id,
                artifacts_root=stack.artifacts_root,
                skill_execution_mode="SYNC",
                platform_settings=_seed_platform_settings(),
            )
        finally:
            if previous_redis_url is None:
                os.environ.pop("REDIS_URL", None)
            else:
                os.environ["REDIS_URL"] = previous_redis_url
        if str(getattr(args, "scenario", "")) == "egress_artifact_registration":
            mcp_url, mcp_server = _start_mcp_probe()
            mcp_key = _seed_mcp(
                datastore.database_url,
                tenant_id=stack.tenant_id,
                agent_id=seeded.agent_id,
                mcp_url=mcp_url,
            )
        stack.start()
        draft_key = "baseline-draft"
        draft_id = _seed_draft(stack, seeded, draft_key)
        skill_rows = db_rows(
            datastore.database_url,
            "SELECT key FROM control.skill WHERE id = $1",
            seeded.skill_id,
        )
        if not skill_rows:
            raise RuntimeError("seeded skill not found")
        skill_key = str(skill_rows[0]["key"])
        calls = build_tool_sequence(
            skill_key=skill_key,
            draft_id=draft_id,
            draft_key=draft_key,
            tool_count=getattr(args, "tool_count", None),
            long_draft_sec=int(getattr(args, "long_draft_sec", 0) or 0),
            mcp_key=mcp_key,
        )
        probe = ScriptedProbeServer(calls)
        probe.start()
        bind_probe_credential(datastore.database_url, seeded.credential_id, f"{probe.url}/v1")

        admin_dsn = _dsn(datastore.admin_database_url)
        target_dsn = _dsn(datastore.database_url)
        runtime_url = stack.instance("agent-runtime").url
        redis_url = datastore.redis_url
        postgres_container = _container_by_port(urlsplit(datastore.database_url).port or 5432)
        redis_container = _container_by_port(urlsplit(datastore.redis_url).port or 6379)
        unit_urls = {unit: stack.instance(unit).url for unit in UNITS}
        unit_metrics_before = {unit: _scrape_metrics(url) for unit, url in unit_urls.items()}
        runtime_metrics_before = unit_metrics_before["agent-runtime"]

        # 空闲背景速率（同一栈、同一批后台进程，无 Run）。
        time.sleep(2.0)
        disk_monitor = HostDiskMonitor()
        disk_monitor.start()
        redis_idle_before = _redis_snapshot(redis_url)
        postgres_container_idle_before = _container_io_snapshot(postgres_container)
        redis_container_idle_before = _container_io_snapshot(redis_container)
        idle_before = pg_snapshot(admin_dsn, datastore_name)
        idle_start_mono = time.monotonic()
        time.sleep(args.idle_sec)
        idle_after = pg_snapshot(admin_dsn, datastore_name)
        redis_idle_after = _redis_snapshot(redis_url)
        postgres_container_idle_after = _container_io_snapshot(postgres_container)
        redis_container_idle_after = _container_io_snapshot(redis_container)
        idle_end_mono = time.monotonic()
        idle_sec = float(idle_after["at"] - idle_before["at"])

        monitor = RunMonitor(
            admin_dsn=admin_dsn, target_dsn=target_dsn, db_name=datastore_name
        )
        monitor.start()

        redis_run_before = _redis_snapshot(redis_url)
        postgres_container_run_before = _container_io_snapshot(postgres_container)
        redis_container_run_before = _container_io_snapshot(redis_container)
        run_before = pg_snapshot(admin_dsn, datastore_name)
        wall_start = time.monotonic()
        with http_client(timeout_sec=60.0) as client:
            post = post_run(
                client,
                runtime_url,
                tenant_id=stack.tenant_id,
                agent_id=seeded.agent_id,
                user_id=seeded.user_id,
                text="继续完成业务",
                internal_token=stack.internal_token,
                timeout_sec=60.0,
            )
        if post.run_id is None:
            raise RuntimeError(f"run admission failed: status={post.status_code} body={post.body[:1000]}")
        run_id = post.run_id
        monitor.set_run_id(run_id)
        timeout_at = time.monotonic() + args.timeout_sec
        while not monitor.terminal_event.is_set() and time.monotonic() < timeout_at:
            time.sleep(0.2)
        if not monitor.terminal_event.is_set():
            raise TimeoutError(f"run {run_id} did not reach terminal within {args.timeout_sec}s")
        wall_elapsed = time.monotonic() - wall_start
        time.sleep(args.settle_sec)
        monitor.stop()
        monitor.join(timeout=10.0)
        run_after = pg_snapshot(admin_dsn, datastore_name)
        redis_run_after = _redis_snapshot(redis_url)
        postgres_container_run_after = _container_io_snapshot(postgres_container)
        redis_container_run_after = _container_io_snapshot(redis_container)
        run_window_end_mono = time.monotonic()
        disk_monitor.stop()
        unit_metrics_after = {unit: _scrape_metrics(url) for unit, url in unit_urls.items()}
        runtime_metrics_after = unit_metrics_after["agent-runtime"]

        run_row = db_rows(
            datastore.database_url,
            "SELECT status::text AS status, error_code, execution_epoch, lease_owner "
            "FROM runtime.run_record WHERE id = $1",
            run_id,
        )[0]
        events = _event_counts(datastore.database_url, run_id)
        audits = _audit_counts(datastore.database_url, run_id, stack.tenant_id)
        artifact_count = db_scalar(
            datastore.database_url,
            "SELECT count(*) FROM runtime.artifact WHERE run_id = $1",
            run_id,
        )
        monitor_stats = {
            "samples": monitor.samples,
            "poll_count": monitor.poll_count,
            "max_active": monitor.max_active,
            "max_idle_in_tx": monitor.max_idle_in_tx,
            "max_xact_age_sec": round(monitor.max_xact_age_sec, 3),
            "max_idle_tx_age_sec": round(monitor.max_idle_tx_age_sec, 3),
            "max_query_age_sec": round(monitor.max_query_age_sec, 3),
            "max_lock_waiting": monitor.max_lock_waiting,
            "longest_tx": monitor.longest_tx,
        }

        # 扣除空闲背景速率，得到本次 Run 的净语句数与事务数。
        idle_stmt = idle_after["statements"]
        run_stmt_before = run_before["statements"]
        run_stmt_after = run_after["statements"]
        all_ids = set(run_stmt_before) | set(run_stmt_after) | set(idle_stmt)
        idle_queries: dict[str, int] = {}
        # idle_before 的 queryid 直接可用；dw 速率为 (after-before)/idle_sec。
        for queryid in set(idle_after["statements"]) | set(idle_before["statements"]):
            before_calls = int(idle_before["statements"].get(queryid, {}).get("calls", 0))
            after_calls = int(idle_after["statements"].get(queryid, {}).get("calls", 0))
            idle_queries[queryid] = max(0, after_calls - before_calls)
        rows: list[dict[str, Any]] = []
        total_net_calls = 0.0
        total_net_exec_ms = 0.0
        total_net_blks_read = 0.0
        total_net_blks_hit = 0.0
        total_net_wal = 0.0
        for queryid in all_ids:
            after = run_stmt_after.get(queryid)
            before = run_stmt_before.get(queryid, {"calls": 0, "total_exec_ms": 0.0, "shared_blks_hit": 0, "shared_blks_read": 0, "wal_bytes": 0, "query": ""})
            query_text = str((after or before).get("query", ""))
            calls_delta = int((after or {}).get("calls", 0)) - int(before.get("calls", 0))
            idle_per_sec = idle_queries.get(queryid, 0) / idle_sec if idle_sec > 0 else 0.0
            expected_idle = idle_per_sec * wall_elapsed
            net_calls = calls_delta - expected_idle
            if queryid in run_stmt_before and queryid not in run_stmt_after:
                net_calls = -int(before.get("calls", 0))
            net_exec = float((after or {}).get("total_exec_ms", 0.0)) - float(before.get("total_exec_ms", 0.0))
            net_read = int((after or {}).get("shared_blks_read", 0)) - int(before.get("shared_blks_read", 0))
            net_hit = int((after or {}).get("shared_blks_hit", 0)) - int(before.get("shared_blks_hit", 0))
            net_wal = int((after or {}).get("wal_bytes", 0)) - int(before.get("wal_bytes", 0))
            net_blk_read_ms = float((after or {}).get("blk_read_time", 0.0)) - float(
                before.get("blk_read_time", 0.0)
            )
            net_blk_write_ms = float((after or {}).get("blk_write_time", 0.0)) - float(
                before.get("blk_write_time", 0.0)
            )
            if MONITOR_MARKER in query_text:
                continue
            # 背景语句只扣 calls，不按比例扣 exec/blks（量级很小）；极少数负值不隐去。
            rows.append(
                {
                    "queryid": queryid,
                    "query": query_text,
                    "calls_delta": calls_delta,
                    "expected_idle_calls": round(expected_idle, 2),
                    "net_calls": round(net_calls, 1),
                    "net_exec_ms": net_exec,
                    "net_blks_read": net_read,
                    "net_blks_hit": net_hit,
                    "net_wal_bytes": net_wal,
                    "net_blk_read_ms": net_blk_read_ms,
                    "net_blk_write_ms": net_blk_write_ms,
                }
            )
            if net_calls > 0:
                total_net_calls += net_calls
            if net_exec > 0:
                total_net_exec_ms += net_exec
            if net_read > 0:
                total_net_blks_read += net_read
            if net_hit > 0:
                total_net_blks_hit += net_hit
            if net_wal > 0:
                total_net_wal += net_wal
        rows.sort(key=lambda row: (-row["net_calls"], row["query"]))
        idle_counters = idle_after["counters"]
        idle_before_counters = idle_before["counters"]
        idle_commits = idle_counters["xact_commit"] - idle_before_counters["xact_commit"]
        raw_commits = run_after["counters"]["xact_commit"] - run_before["counters"]["xact_commit"]
        raw_rollbacks = run_after["counters"]["xact_rollback"] - run_before["counters"]["xact_rollback"]
        idle_rollbacks = (
            idle_after["counters"]["xact_rollback"]
            - idle_before_counters["xact_rollback"]
        )
        net_commits = raw_commits - (idle_commits / idle_sec) * wall_elapsed - monitor.poll_count
        net_rollbacks = raw_rollbacks - (idle_rollbacks / idle_sec) * wall_elapsed
        counter_deltas = {
            key: run_after["counters"][key] - run_before["counters"][key]
            for key in run_after["counters"]
        }
        idle_counter_deltas = {
            key: idle_after["counters"][key] - idle_before["counters"][key]
            for key in idle_after["counters"]
        }
        counter_deltas_net = {
            key: round(
                value - (idle_counter_deltas.get(key, 0.0) / idle_sec) * wall_elapsed, 3
            )
            for key, value in counter_deltas.items()
        }
        idle_instance_deltas = {
            key: idle_after["instance_counters"][key]
            - idle_before["instance_counters"][key]
            for key in idle_after["instance_counters"]
        }
        run_instance_raw = {
            key: run_after["instance_counters"][key]
            - run_before["instance_counters"][key]
            for key in run_after["instance_counters"]
        }
        run_instance_net = {
            key: round(
                value - (idle_instance_deltas.get(key, 0) / idle_sec) * wall_elapsed, 2
            )
            for key, value in run_instance_raw.items()
        }
        postgres_container_idle = _delta_counters(
            postgres_container_idle_before, postgres_container_idle_after
        )
        postgres_container_run = _delta_counters(
            postgres_container_run_before, postgres_container_run_after
        )
        redis_container_idle = _delta_counters(
            redis_container_idle_before, redis_container_idle_after
        )
        redis_container_run = _delta_counters(
            redis_container_run_before, redis_container_run_after
        )
        redis_window = _redis_window(
            redis_run_before,
            redis_run_after,
            redis_idle_before,
            redis_idle_after,
            idle_sec,
            wall_elapsed,
        )
        host_disk = {
            "idle": disk_monitor.summary(idle_start_mono, idle_end_mono),
            "run": disk_monitor.summary(wall_start, run_window_end_mono),
            "note": (
                "宿主 iostat 为该机整盘速率（含同机其他进程）；本地 Docker/OrbStack 场景仅作量级参考，"
                "生产应按 PG/Redis 各自节点采 iostat/node_exporter。"
            ),
        }
        unit_metrics_deltas: dict[str, dict[str, float]] = {}
        for unit in UNITS:
            before_values = _metrics_values(unit_metrics_before[unit])
            after_values = _metrics_values(unit_metrics_after[unit])
            if unit == "agent-runtime":
                metrics_deltas = {
                    key: after_values.get(key, 0.0) - before_values.get(key, 0.0)
                    for key in set(before_values) | set(after_values)
                }
                metrics_deltas = {
                    key: value
                    for key, value in sorted(metrics_deltas.items())
                    if abs(value) > 1e-12
                }
            unit_deltas = {
                key: after_values.get(key, 0.0) - before_values.get(key, 0.0)
                for key in set(before_values) | set(after_values)
            }
            unit_metrics_deltas[unit] = {
                key: value for key, value in sorted(unit_deltas.items()) if abs(value) > 1e-12
            }
        db_by_unit: dict[str, dict[str, float]] = {}
        for unit, deltas in unit_metrics_deltas.items():
            statements = 0.0
            transactions = 0.0
            commits = 0.0
            for key, value in deltas.items():
                if key.startswith("db_statements_total{"):
                    statements += value
                elif key.startswith("db_transactions_total{"):
                    transactions += value
                elif key.startswith("db_commit_seconds_count"):
                    commits += value
            db_by_unit[unit] = {
                "statements": round(statements, 1),
                "transactions": round(transactions, 1),
                "commits": round(commits, 1),
            }
        run_window_payload = {
            "elapsed_sec": round(wall_elapsed, 3),
            "snapshot_window_sec": round(run_window_end_mono - wall_start, 3),
            "xact_commit_raw": raw_commits,
            "xact_rollback_raw": raw_rollbacks,
            "monitor_poll_subtracted": monitor.poll_count,
            "xact_commit_net": round(net_commits, 1),
            "xact_rollback_net": round(net_rollbacks, 1),
            "statement_calls_net": round(total_net_calls, 1),
            "statement_exec_ms_net": round(total_net_exec_ms, 1),
            "statement_blks_read_net": round(total_net_blks_read, 1),
            "statement_blks_hit_net": round(total_net_blks_hit, 1),
            "statement_wal_bytes_net": round(total_net_wal, 1),
            "counter_deltas_raw": counter_deltas,
            "counter_deltas_net": counter_deltas_net,
            "instance_counters_raw": run_instance_raw,
            "instance_counters_net": run_instance_net,
            "activity": monitor_stats,
        }
        block_size = int(run_before.get("block_size", 8192))
        control_input = load_redis_control_input(
            getattr(args, "redis_control_metrics", None)
        )
        if not control_input.get("latency_us_by_master"):
            control_input = run_async(lambda: _measure_redis_control_scripts(redis_url))
        redis_control = redis_control_metrics(
            redis_run_after,
            latency_us_by_master=control_input.get("latency_us_by_master"),
            tenant_hot_master=control_input.get("tenant_hot_master"),
        )
        if "scripts" in control_input:
            redis_control["scripts"] = control_input["scripts"]
        redis_window["control"] = redis_control
        environment = {
            "pg_version": str(run_before.get("server_version", "unknown")),
            "pg_block_size": block_size,
            "redis_version": str(redis_run_after.get("meta", {}).get("redis_version", "unknown")),
            "redis_role": str(redis_run_after.get("meta", {}).get("role", "unknown")),
        }
        io_summary = {
            "logical": logical_io_summary(run_window_payload, block_size=block_size),
            "physical": physical_io_summary(
                host_disk["run"], postgres_container_run, redis_container_run
            ),
        }
        evidence = evidence_metrics(target_dsn, rows)
        result = {
            "schema_version": BASELINE_SCHEMA_VERSION,
            "scenario": str(getattr(args, "scenario", "single_run_195_193")),
            "scenario_mode": str(getattr(args, "scenario_mode", "normal")),
            "source": source_at_collection,
            "environment": environment,
            "captured_at": started_at,
            "profile": {
                "tool_calls_planned": len(calls),
                "model_calls_planned": len(calls) + 1,
                "tool_mix": dict(Counter(call.kind for call in calls)),
                "scripted_model_latency_ms": 0,
                "tool_commands": (
                    "workspace writes report.txt; deliver_artifact; MCP probe egress"
                    if mcp_key is not None
                    else "true (one draft marker write); SYNC skill sleep_sec=0"
                ),
                "notes": (
                    "真实 MCP egress + write_artifact/deliver_artifact 产物登记"
                    if mcp_key is not None
                    else "无 deliver_artifact 与外部 egress（240 次）审计路径；ctx compaction 未触发"
                ),
            },
            "run": {
                "run_id": str(run_id),
                "status": str(run_row["status"]),
                "error_code": run_row["error_code"],
                "execution_epoch": run_row["execution_epoch"],
                "wall_sec": round(wall_elapsed, 3),
                "probe_stats": probe.stats(),
                "events_total": sum(events.values()),
                "events_by_type": events,
                "audits": audits,
                "artifact_registrations": int(artifact_count or 0),
            },
            "idle_window": {
                "sec": round(idle_sec, 3),
                "xact_commit": idle_commits,
                "xact_commit_per_sec": round(idle_commits / idle_sec, 3) if idle_sec > 0 else 0.0,
            },
            "run_window": run_window_payload,
            "disk_io": {
                "host_iostat": host_disk,
                "containers": {
                    "postgres": {
                        "name": postgres_container,
                        "idle": postgres_container_idle,
                        "run": postgres_container_run,
                    },
                    "redis": {
                        "name": redis_container,
                        "idle": redis_container_idle,
                        "run": redis_container_run,
                    },
                    "note": "容器 cgroup io.stat 含整容器累计读写字节（本地 Docker/OrbStack；数据卷为 host bind mount 时可能不完整，配合 PG WAL/Redis AOF 与宿主 iostat 看）",
                },
            },
            "stage_breakdown": stage_breakdown(metrics_deltas),
            "io_summary": io_summary,
            "evidence_metrics": evidence,
            "redis": redis_window,
            "top_statements": [_summary_row(row) for row in rows[:40]],
            "statements": rows,
            "runtime_metrics_deltas": metrics_deltas,
            "unit_metrics_deltas": unit_metrics_deltas,
            "db_metrics_by_unit": db_by_unit,
            "cleanup": {"datastore": datastore_name, "root": str(root)},
        }
        output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        for unit, text in unit_metrics_before.items():
            (output_path.parent / f"{output_path.stem}.{unit}.metrics_before.txt").write_text(
                text, encoding="utf-8"
            )
        for unit, text in unit_metrics_after.items():
            (output_path.parent / f"{output_path.stem}.{unit}.metrics_after.txt").write_text(
                text, encoding="utf-8"
            )
        print(json.dumps({
            "output": str(output_path),
            "run_id": str(run_id),
            "status": str(run_row["status"]),
            "wall_sec": round(wall_elapsed, 3),
            "probe_stats": probe.stats(),
            "xact_commit_net": round(net_commits, 1),
            "statement_calls_net": round(total_net_calls, 1),
            "statement_exec_ms_net": round(total_net_exec_ms, 1),
            "activity": monitor_stats,
            "events_total": sum(events.values()),
            "audits": audits,
            "db_metrics_by_unit": db_by_unit,
            "disk_io": {
                "host_iostat_idle": host_disk["idle"],
                "host_iostat_run": host_disk["run"],
                "postgres_container_run": postgres_container_run,
                "redis_container_run": redis_container_run,
                "wal_run_net": {
                    key: run_instance_net.get(key)
                    for key in (
                        "wal.wal_bytes",
                        "wal.wal_records",
                        "wal.wal_write",
                        "wal.wal_sync",
                    )
                },
                "bgwriter_run_net": {
                    key: run_instance_net.get(key)
                    for key in (
                        "bgwriter.buffers_checkpoint",
                        "bgwriter.buffers_backend",
                        "bgwriter.buffers_alloc",
                        "bgwriter.checkpoints_timed",
                        "bgwriter.checkpoints_req",
                    )
                },
            },
            "redis_run": {
                "commands_net": redis_window["run"]["total_commands_processed_net"],
                "commands_raw": redis_window["run"]["total_commands_processed_raw"],
                "cpu_total_ms_net": redis_window["run"]["cpu_total_ms_net"],
                "aof_bytes_net": redis_window["run"]["aof_current_size_delta_net"],
                "net_in_bytes_net": redis_window["run"]["net_input_bytes_net"],
                "net_out_bytes_net": redis_window["run"]["net_output_bytes_net"],
                "used_memory_end": redis_window["run"]["used_memory_end"],
            },
            "top_statements": [_summary_row(row) for row in rows[:15]],
        }, ensure_ascii=False, indent=2))
        return result
    finally:
        if disk_monitor is not None and disk_monitor.is_alive():
            disk_monitor.stop()
        if monitor is not None and monitor.is_alive():
            monitor.stop()
            monitor.join(timeout=10.0)
        if probe is not None:
            probe.stop()
        if mcp_server is not None:
            _stop_mcp_probe(mcp_server)
        if stack is not None:
            try:
                stack.teardown()
            except BaseException as exc:  # noqa: BLE001
                print(f"teardown failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        elif datastore_name:
            from tests.acceptance.datastores import drop_datastore

            drop_datastore(datastore_name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        default=str(Path(__file__).with_name("current-baseline.json")),
        help="JSON result path",
    )
    parser.add_argument("--idle-sec", type=float, default=10.0)
    parser.add_argument("--settle-sec", type=float, default=2.0)
    parser.add_argument("--timeout-sec", type=float, default=1800.0)
    parser.add_argument("--scenario", default="single_run_195_193")
    parser.add_argument("--scenario-mode", choices=sorted(SCENARIO_MODES), default="normal")
    parser.add_argument("--tool-count", type=int, default=None)
    parser.add_argument("--long-draft-sec", type=int, default=0)
    parser.add_argument("--redis-control-metrics", default=None)
    parser.add_argument("--allow-overwrite", action="store_true")
    args = parser.parse_args()
    run_profile(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
