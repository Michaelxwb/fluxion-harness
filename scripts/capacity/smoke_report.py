"""pytest 插件：把 `smoke_run` 的 `LoadReport` 打成一行机器可读指标。

用途：做 25/50/100 用户阶梯时，即使 SLO 断言失败也能拿到本次真实数字（admission、
first-delta、系统错误、PG 连接/idle-in-tx、wall）。插件不改变测试结论，只旁路读取 fixture。

用法：

```bash
PYTHONPATH=scripts/capacity MUAD_SMOKE_METRICS_OUT=/tmp/ladder-25.json \
CAPACITY_LOAD_USERS=25 uv run pytest -q -p smoke_report \
  tests/acceptance/capacity/test_capacity_smoke.py
```
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_REPO_ROOT = Path(__file__).resolve().parents[2]
_WRITTEN_PATHS: list[Path] = []
_SOURCE_DIRS = ("apps", "packages", "migrations")
_SOURCE_SUFFIXES = frozenset(
    {".py", ".ts", ".tsx", ".sql", ".json", ".toml", ".ini", ".yaml", ".yml"}
)
_SOURCE_SKIPPED_PARTS = frozenset({"__pycache__", "node_modules", "dist", ".venv"})


def _source_metadata() -> dict[str, str]:
    digest = hashlib.sha256()
    paths: list[Path] = []
    for base in _SOURCE_DIRS:
        directory = _REPO_ROOT / base
        if not directory.is_dir():
            continue
        for path in directory.rglob("*"):
            if not path.is_file() or path.suffix not in _SOURCE_SUFFIXES:
                continue
            if any(part in _SOURCE_SKIPPED_PARTS for part in path.relative_to(_REPO_ROOT).parts):
                continue
            paths.append(path)
    for path in sorted(paths, key=lambda item: item.relative_to(_REPO_ROOT).as_posix()):
        digest.update(path.relative_to(_REPO_ROOT).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    try:
        revision = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        revision = "unknown"
    return {"revision": revision, "digest": digest.hexdigest()}


async def _pg_metadata(database_url: str) -> dict[str, str | int]:
    from scripts.probe_runtime_pg import pg_connection

    async with pg_connection(database_url) as connection:
        row = await connection.fetchrow(
            "SELECT current_setting('server_version'), current_setting('block_size')"
        )
        if row is None:
            raise ValueError("PostgreSQL settings missing")
        return {"pg_version": str(row[0]), "pg_block_size": int(row[1])}


def _environment_metadata() -> dict[str, str | int]:
    """采集时读取真实 PG/Redis 版本（与容量栈同一本地服务，不替代栈内断言）。"""
    database_url = os.environ.get("DATABASE_URL", "").strip()
    redis_url = os.environ.get("REDIS_URL", "").strip()
    if not database_url or not redis_url:
        try:
            from muad_common import SharedSettings

            settings = SharedSettings()
            database_url = database_url or str(settings.database_url or "")
            redis_url = redis_url or str(settings.redis_url or "")
        except Exception as exc:  # noqa: BLE001 - never log a connection string
            logger.warning("smoke_settings_unavailable error=%s", type(exc).__name__)
    if not database_url or not redis_url:
        return {}
    box: dict[str, str | int] = {}

    def pg_query() -> None:
        try:
            box.update(asyncio.run(_pg_metadata(database_url)))
        except Exception as exc:  # noqa: BLE001 - missing metadata fails finalization
            logger.warning("smoke_postgres_unavailable error=%s", type(exc).__name__)

    thread = threading.Thread(target=pg_query, daemon=True)
    thread.start()
    thread.join(timeout=10)
    if thread.is_alive():
        logger.warning("smoke_postgres_timeout")
    try:
        import redis

        client = redis.Redis.from_url(redis_url, decode_responses=True)
        try:
            info = client.info()
            if not isinstance(info, Mapping):
                raise ValueError("Redis INFO 响应无效")
            box["redis_version"] = str(info.get("redis_version", "unknown"))
            box["redis_role"] = str(info.get("role", "unknown"))
        finally:
            client.close()
    except Exception as exc:  # noqa: BLE001 - missing metadata fails finalization
        logger.warning("smoke_redis_unavailable error=%s", type(exc).__name__)
    return {
        "pg_version": box.get("pg_version", ""),
        "pg_block_size": box.get("pg_block_size", 0),
        "redis_version": box.get("redis_version", ""),
        "redis_role": box.get("redis_role", ""),
    }


def _latency(summary: Any) -> dict[str, float] | None:
    if summary is None:
        return None
    return {
        "count": float(summary.count),
        "p50": round(float(summary.p50), 1),
        "p95": round(float(summary.p95), 1),
        "p99": round(float(summary.p99), 1),
        "max": round(float(summary.maximum), 1),
    }


def summarize(report: Any, *, include_unit_metrics: bool = False) -> dict[str, Any]:
    """从 `LoadReport` 取阶梯关心的字段；不重算、不补造缺失值。"""
    rate = report.postgres_rate()
    payload: dict[str, Any] = {
        "users": report.effective_users,
        "attempts": report.attempts(),
        "admitted": len(report.admitted()),
        "completed": len(report.completed()),
        "wall_seconds": round(float(report.wall_seconds()), 2),
        "admission_ms": _latency(report.admission_latency()),
        "first_delta_ms": _latency(report.first_delta_latency()),
        **{key: _latency(value) for key, value in report.notification_metrics().items()},
        "missing_notifications": report.missing_notifications,
        "system_error_ratio": round(float(report.system_error_ratio()), 4),
        "failures": dict(report.failure_counts()),
        "max_connections_total": report.max_connections_total,
        "max_idle_in_tx": report.max_idle_in_tx,
        "postgres": {
            "commits_per_sec": round(float(rate.commits_per_sec), 2),
            "event_rows_per_sec": round(float(rate.event_rows_per_sec), 2),
            "wal_bytes_per_sec": round(float(rate.wal_bytes_per_sec), 1),
        },
    }
    if include_unit_metrics:
        payload["unit_metrics"] = {
            unit: dict(metrics) for unit, metrics in report.unit_metric_deltas.items()
        }
    return payload


def _write(payload: Mapping[str, Any]) -> None:
    target = os.environ.get("MUAD_SMOKE_METRICS_OUT", "").strip()
    if not target:
        return
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = dict(payload)
    document["source"] = _source_metadata()
    environment = _environment_metadata()
    if environment:
        document["environment"] = environment
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    _WRITTEN_PATHS.append(path)


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    """补写真实 pytest 退出码，供性能门禁核验容量测试确实全绿。"""
    del session
    for path in _WRITTEN_PATHS:
        if not path.is_file():
            continue
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        document["pytest_exitstatus"] = int(exitstatus)
        path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")


def pytest_runtest_call(item: Any) -> None:
    """在测试函数执行前读已建好的模块级 fixture；断言失败也不影响这份记录。"""
    report = getattr(item, "funcargs", {}).get("smoke_run")
    if report is None:
        report = getattr(item, "funcargs", {}).get("load_run")
    if report is None:
        return
    payload = summarize(report)
    print("SMOKE-METRICS " + json.dumps(payload, ensure_ascii=False, sort_keys=True))
    _write(summarize(report, include_unit_metrics=True))
