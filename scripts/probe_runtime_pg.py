"""Pod 内只读 PostgreSQL 环境探针（供性能/容量分析与上线前检查）。

读取 Pod 的 DATABASE_URL（支持 postgresql+asyncpg:// 前缀），默认只读事务
（default_transaction_read_only=on）与 5s statement_timeout；不输出连接串或密码。

检查内容：
1) 版本、当前库、recovery/只读状态、关键 PG settings；
2) 扩展与统计视图可用性（pg_stat_statements / pg_stat_wal / pg_stat_io）；
3) 连接与活动会话、长事务、锁等待、复制状态；
4) 数据库统计与空闲窗口增量（xact_commit/rollback、blks、pg_stat_statements calls）；
5) 表大小、行统计、HOT 更新比例（n_tup_hot_upd）、reloptions；
6) 关键表索引清单、索引扫描次数、无效索引；
7) 迁移版本与关键表/列存在性（模型 live 表、run_lease/task_execution_lease、last_checkpoint_id 等）；
8) pg_stat_statements Top SQL（按总耗时与 calls，仅导出指纹）。

用法（Pod 内，无需仓库路径）：
    python3 probe_runtime_pg.py
    python3 probe_runtime_pg.py --sample-sec 10
    python3 probe_runtime_pg.py --database-url 'postgresql://...'
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import sys
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from urllib.parse import unquote, urlsplit

try:
    import asyncpg  # type: ignore[import-untyped]
except ImportError:
    print(
        "缺少依赖 asyncpg：Pod 镜像中应由 agent-runtime/worker 提供，请确认 python3 -c 'import asyncpg'",
        file=sys.stderr,
    )
    raise SystemExit(2) from None


SETTINGS = [
    "max_connections",
    "superuser_reserved_connections",
    "shared_buffers",
    "work_mem",
    "maintenance_work_mem",
    "effective_cache_size",
    "wal_level",
    "synchronous_commit",
    "fsync",
    "full_page_writes",
    "wal_compression",
    "max_wal_size",
    "min_wal_size",
    "checkpoint_timeout",
    "checkpoint_completion_target",
    "autovacuum",
    "autovacuum_naptime",
    "autovacuum_max_workers",
    "autovacuum_vacuum_scale_factor",
    "autovacuum_analyze_scale_factor",
    "track_io_timing",
    "random_page_cost",
    "effective_io_concurrency",
    "max_parallel_workers",
    "max_parallel_workers_per_gather",
    "statement_timeout",
    "idle_in_transaction_session_timeout",
    "lock_timeout",
    "deadlock_timeout",
    "jit",
    "log_min_duration_statement",
    "shared_preload_libraries",
    "pg_stat_statements.track",
    "pg_stat_statements.track_planning",
    "pg_stat_statements.max",
    "listen_addresses",
    "port",
    "max_replication_slots",
    "max_wal_senders",
    "archive_mode",
]

KEY_TABLES = [
    ("runtime", "conversation"),
    ("runtime", "run_record"),
    ("runtime", "run_continuation"),
    ("runtime", "run_submission"),
    ("runtime", "runtime_snapshot"),
    ("runtime", "canonical_event"),
    ("runtime", "artifact"),
    ("runtime", "run_interrupt"),
    ("runtime", "user_memory"),
    ("runtime", "memory_consolidation_job"),
    ("runtime", "tool_operation"),
    ("runtime", "tool_result_inbox"),
    ("runtime", "tool_control_outbox"),
    ("runtime", "message_delivery"),
    ("runtime", "message_delivery_attempt"),
    ("runtime", "channel_notification"),
    ("runtime", "channel_upload"),
    ("runtime", "learning_job"),
    ("runtime", "model_capacity"),
    ("runtime", "model_dispatch_state"),
    ("runtime", "model_call_lease"),
    ("runtime", "model_invocation_audit"),
    ("runtime", "tool_call_audit"),
    ("runtime", "egress_audit"),
    ("task", "workspace"),
    ("task", "workspace_lease"),
    ("task", "task_execution"),
    ("task", "task_execution_checkpoint"),
    ("task", "task_event"),
    ("task", "task_delivery"),
    ("task", "message_outbox"),
    ("task", "runtime_result_outbox"),
    ("task", "task_schedule"),
    ("task", "schedule_fire"),
    ("control", "model_definition"),
    ("control", "model_deployment"),
    ("control", "model_credential"),
    ("control", "model_quota_group"),
]

PRESENCE_CHECKS = [
    "runtime.model_capacity",
    "runtime.model_dispatch_state",
    "runtime.model_call_lease",
    "runtime.run_lease",
    "task.task_execution_lease",
    "runtime.runtime_snapshot",
]

KEY_COLUMNS = [
    ("runtime", "conversation", "update_time"),
    ("runtime", "conversation", "last_message_at"),
    ("runtime", "run_record", "lease_owner"),
    ("runtime", "run_record", "lease_until"),
    ("runtime", "run_record", "heartbeat_at"),
    ("runtime", "run_record", "execution_epoch"),
    ("task", "task_execution", "lease_owner"),
    ("task", "task_execution", "lease_until"),
    ("task", "task_execution", "heartbeat_at"),
    ("task", "task_execution", "lease_epoch"),
    ("task", "task_execution", "last_checkpoint_id"),
    ("runtime", "runtime_snapshot", "run_id"),
    ("runtime", "runtime_snapshot", "content_hash"),
]


def _norm_url(raw: str) -> str:
    url = raw.strip()
    if url.startswith("postgresql+asyncpg://"):
        return "postgresql://" + url[len("postgresql+asyncpg://") :]
    if url.startswith("postgres+asyncpg://"):
        return "postgresql://" + url[len("postgres+asyncpg://") :]
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    if not url.startswith("postgresql://"):
        raise ValueError("DATABASE_URL 必须以 postgresql(+asyncpg):// 或 postgres:// 开头")
    return url


def _safe_error(exc: BaseException) -> str:
    # 驱动异常可包含 DSN、凭据和 SQL 原文，只暴露错误类型或本地固定的采样原因。
    return str(exc) if isinstance(exc, PgSampleError) else type(exc).__name__


def _print_section(title: str) -> None:
    print()
    print(f"=== {title} ===")


def _fmt_size(value: object) -> str:
    return str(value) if value is not None else "n/a"


async def _show_identity(conn: asyncpg.Connection) -> None:
    _print_section("连接与版本")
    row = await conn.fetchrow(
        """
        SELECT version() AS version,
               (SELECT datname FROM pg_stat_activity WHERE pid = pg_backend_pid()) AS database,
               current_user AS db_user,
               COALESCE(inet_server_addr()::text, 'local') AS server_addr,
               inet_server_port() AS server_port,
               pg_is_in_recovery() AS in_recovery,
               current_setting('transaction_read_only') AS read_only,
               current_setting('server_version_num') AS server_version_num,
               pg_postmaster_start_time() AS postmaster_start,
               pg_conf_load_time() AS conf_load_time,
               now() - pg_postmaster_start_time() AS uptime
        """
    )
    print(f"version={row['version']}")
    print(
        f"database={row['database']} user={row['db_user']} "
        f"server={row['server_addr']}:{row['server_port']} "
        f"in_recovery={row['in_recovery']} read_only={row['read_only']} "
        f"server_version_num={row['server_version_num']}"
    )
    print(
        f"postmaster_start={row['postmaster_start']} uptime={row['uptime']} "
        f"conf_load_time={row['conf_load_time']}"
    )


async def _show_settings(conn: asyncpg.Connection) -> None:
    _print_section("关键 PG settings")
    rows = await conn.fetch(
        """
        SELECT name, setting, COALESCE(unit, '') AS unit, source, pending_restart
          FROM pg_settings
         WHERE name = ANY($1::text[])
         ORDER BY name
        """,
        SETTINGS,
    )
    for row in rows:
        unit = f" {row['unit']}" if row["unit"] else ""
        restart = " [pending_restart]" if row["pending_restart"] else ""
        print(f"  {row['name']} = {row['setting']}{unit}  ({row['source']}){restart}")


async def _show_extensions(conn: asyncpg.Connection) -> None:
    _print_section("扩展与统计视图")
    rows = await conn.fetch("SELECT extname, extversion FROM pg_extension ORDER BY extname")
    print("extensions: " + (", ".join(f"{r['extname']}={r['extversion']}" for r in rows) or "(none)"))
    checks = await conn.fetchrow(
        """
        SELECT to_regclass('pg_catalog.pg_stat_io')::text AS pg_stat_io,
               to_regclass('pg_catalog.pg_stat_wal')::text AS pg_stat_wal,
               to_regclass('pg_stat_statements')::text AS pg_stat_statements
        """
    )
    print(
        "views: "
        + ", ".join(f"{key}={checks[key] or 'absent'}" for key in checks.keys())
    )


async def _show_activity(monitor: PgMonitor) -> None:
    _print_section("连接与活动会话（目标库）")
    conn, target = monitor.connection, monitor.target
    row = await conn.fetchrow(
        """
        SELECT
            count(*) FILTER (WHERE state = 'active') AS active,
            count(*) FILTER (WHERE state LIKE 'idle in transaction%') AS idle_in_tx,
            count(*) FILTER (WHERE wait_event_type = 'Lock') AS lock_wait,
            max(EXTRACT(EPOCH FROM (now() - xact_start)))
                FILTER (WHERE xact_start IS NOT NULL AND state <> 'idle') AS max_xact_age_s
          FROM pg_stat_activity
         WHERE datname = $1 AND datid = $2
        """,
        target.name, target.oid,
    )
    print(
        f"active={row['active']} idle_in_tx={row['idle_in_tx']} "
        f"lock_wait={row['lock_wait']} max_xact_age_s="
        f"{None if row['max_xact_age_s'] is None else round(float(row['max_xact_age_s']), 2)}"
    )
    backend = await conn.fetchrow(
        """
        SELECT min(backend_start)::text AS min_backend_start,
               max(backend_start)::text AS max_backend_start
          FROM pg_stat_activity
         WHERE datname = $1 AND datid = $2
        """,
        target.name, target.oid,
    )
    if backend is not None:
        print(
            f"backend_start: min={backend['min_backend_start']} "
            f"max={backend['max_backend_start']}"
        )
    await _show_backend_states(conn, target)
    await _show_long_transactions(conn, target)


async def _show_backend_states(conn: asyncpg.Connection, target: PgTarget) -> None:
    rows = await conn.fetch(
        """
        SELECT COALESCE(state, '<null>') AS state,
               COALESCE(wait_event_type, '') AS wait_type,
               COALESCE(wait_event, '') AS wait_event,
               count(*)::int AS n
          FROM pg_stat_activity
         WHERE datname = $1 AND datid = $2
         GROUP BY 1,2,3
         ORDER BY n DESC
         LIMIT 20
        """,
        target.name, target.oid,
    )
    for r in rows:
        print(f"  state={r['state']} wait={r['wait_type']}/{r['wait_event']} count={r['n']}")


async def _show_long_transactions(conn: asyncpg.Connection, target: PgTarget) -> None:
    long_rows = await conn.fetch(
        """
        SELECT pid,
               COALESCE(application_name, '') AS app,
               COALESCE(state, '') AS state,
               ROUND(EXTRACT(EPOCH FROM (now() - xact_start))::numeric, 1) AS xact_age_s,
               ROUND(EXTRACT(EPOCH FROM (now() - query_start))::numeric, 1) AS query_age_s,
               COALESCE(wait_event_type, '') AS wait_type,
               COALESCE(wait_event, '') AS wait_event
          FROM pg_stat_activity
         WHERE datname = $1 AND datid = $2
           AND (xact_start IS NOT NULL OR state = 'active')
         ORDER BY xact_start NULLS LAST, query_start NULLS LAST
         LIMIT 10
        """,
        target.name, target.oid,
    )
    if long_rows:
        print("  最长活跃/事务（不打印 query 文本）：")
        for r in long_rows:
            print(
                f"    pid={r['pid']} app={r['app']} state={r['state']} "
                f"xact_age_s={r['xact_age_s']} query_age_s={r['query_age_s']} "
                f"wait={r['wait_type']}/{r['wait_event']}"
            )


async def _show_replication(conn: asyncpg.Connection) -> None:
    _print_section("复制与 WAL")
    try:
        rows = await conn.fetch(
            """
            SELECT application_name, state, sync_state,
                   COALESCE(client_addr::text, '') AS client,
                   COALESCE(replay_lag::text, '') AS replay_lag
              FROM pg_stat_replication
             ORDER BY application_name
            """
        )
        if rows:
            for r in rows:
                print(
                    f"  replication app={r['application_name']} state={r['state']} "
                    f"sync={r['sync_state']} client={r['client']} replay_lag={r['replay_lag']}"
                )
        else:
            print("  pg_stat_replication: (empty / 非主库)")
    except Exception as exc:  # noqa: BLE001
        print(f"  pg_stat_replication unavailable: {_safe_error(exc)}")
    try:
        row = await conn.fetchrow(
            "SELECT wal_records, wal_fpi, wal_bytes, wal_buffers_full, wal_write, wal_sync FROM pg_stat_wal"
        )
        if row is not None:
            print(
                f"  pg_stat_wal: records={row['wal_records']} fpi={row['wal_fpi']} "
                f"bytes={row['wal_bytes']} buffers_full={row['wal_buffers_full']} "
                f"write={row['wal_write']} sync={row['wal_sync']}"
            )
    except Exception as exc:  # noqa: BLE001
        print(f"  pg_stat_wal unavailable: {_safe_error(exc)}")
    try:
        table = await conn.fetchval("SELECT to_regclass('pg_catalog.pg_stat_io')::text")
        if table:
            rows = await conn.fetch(
                """
                SELECT backend_type, object, context,
                       coalesce(sum(reads), 0)::bigint AS read_ops,
                       coalesce(sum(writes), 0)::bigint AS writes,
                       coalesce(sum(fsyncs), 0)::bigint AS fsyncs
                  FROM pg_stat_io
                 WHERE object IN ('relation', 'wal')
                 GROUP BY 1,2,3
                 ORDER BY backend_type, object, context
                """
            )
            if rows:
                print("  pg_stat_io:")
                for r in rows:
                    print(
                        f"    {r['backend_type']} {r['object']}/{r['context']} "
                        f"reads={r['read_ops']} writes={r['writes']} fsyncs={r['fsyncs']}"
                    )
    except Exception as exc:  # noqa: BLE001
        print(f"  pg_stat_io unavailable: {_safe_error(exc)}")


class PgSampleError(ValueError):
    """采样不完整或不可比，错误仅包含固定原因。"""


@dataclass(frozen=True, slots=True)
class PgTarget:
    name: str
    oid: int
    server_started_us: int


@asynccontextmanager
async def pg_connection(dsn: str, *, database: str | None = None) -> AsyncIterator[asyncpg.Connection]:
    conn = await asyncpg.connect(
        dsn=_norm_url(dsn), database=database, timeout=10, command_timeout=15,
        server_settings={
            "default_transaction_read_only": "on", "statement_timeout": "5000",
            "application_name": "muad_pg_probe",
        },
    )
    try:
        yield conn
    finally:
        await conn.close()


async def _bind_target(
    monitor: asyncpg.Connection, business: asyncpg.Connection, name: str, monitor_database: str,
) -> PgTarget:
    # 同名库或相同 OID 不能证明同实例。监控端必须同时看见业务后端的 PID 和启动时刻。
    backend = await business.fetchrow(
        "SELECT pid, datid, backend_start, pg_postmaster_start_time() AS server_start "
        "FROM pg_stat_activity WHERE pid = pg_backend_pid() AND datname = $1", name,
    )
    if backend is None:
        raise PgSampleError("业务库名与实际连接不符")
    verified = await monitor.fetchval(
        "SELECT (extract(epoch FROM pg_postmaster_start_time()) * 1000000)::bigint "
        "FROM pg_stat_activity a JOIN pg_database d ON a.datid = d.oid "
        "WHERE d.datname = $1 AND d.oid = $2 AND a.pid = $3 AND a.backend_start = $4 "
        "AND pg_postmaster_start_time() = $5 "
        "AND EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = pg_backend_pid() AND datname = $6)",
        name, backend["datid"], backend["pid"], backend["backend_start"], backend["server_start"],
        monitor_database,
    )
    if verified is None:
        raise PgSampleError("监控连接与目标数据库不在同一实例或 OID 错绑")
    return PgTarget(name, int(backend["datid"]), int(verified))


@asynccontextmanager
async def pg_monitor(dsn: str, monitor_database: str = "postgres") -> AsyncIterator[PgMonitor]:
    name = unquote(urlsplit(_norm_url(dsn)).path.removeprefix("/"))
    if not name or not monitor_database or name == monitor_database:
        raise PgSampleError("须明确指定不同的业务库和监控库")
    async with pg_connection(dsn, database=monitor_database) as conn:
        async with pg_connection(dsn) as business:
            target = await _bind_target(conn, business, name, monitor_database)
        yield PgMonitor(conn, target)


@dataclass(frozen=True, slots=True)
class PgCounters:
    xact_commit: int
    xact_rollback: int
    blks_read: int
    blks_hit: int
    tup_returned: int
    tup_fetched: int
    tup_inserted: int
    tup_updated: int
    tup_deleted: int
    temp_bytes: int
    deadlocks: int
    wal_instance_bytes: int

    @property
    def logical_blocks(self) -> int:
        return self.blks_hit + self.blks_read


@dataclass(frozen=True, slots=True)
class StatementTotals:
    calls: int
    total_exec_ms: float
    stats_reset_us: int
    dealloc: int
    plans: int
    total_plan_ms: float
    shared_blks_hit: int
    shared_blks_read: int
    temp_blks_read: int
    temp_blks_written: int
    wal_bytes: int
    tracking_plans: bool


@dataclass(frozen=True, slots=True)
class PgEdge:
    target_oid: int
    server_started_us: int
    stats_reset_us: int | None
    flush_started_at: float
    flushed_at: float
    observed_at: float
    counters: PgCounters
    statements: StatementTotals | None
    # None 只供诊断。0 表示已核对目标库无业务连接，其余为本边界逐条刷新的连接数。
    flushed_connections: int | None = None


@dataclass(frozen=True, slots=True)
class PgDelta:
    counters: PgCounters
    statement_calls: int | None
    server_exec_ms: float | None
    statement_blocks: int | None = None
    statement_plans: int | None = None
    server_plan_ms: float | None = None
    statement_temp_read: int | None = None
    statement_temp_written: int | None = None
    statement_wal_bytes: int | None = None

    @property
    def statement_source(self) -> str:
        if self.statement_calls is None:
            return "pg_stat_statements 不可用，需另采全进程 SQL 计数与客户端耗时"
        return "pg_stat_statements"


def _validate_edge(edge: PgEdge) -> None:
    times = (edge.flush_started_at, edge.flushed_at, edge.observed_at)
    if not all(map(math.isfinite, times)) or not 0 <= times[0] < times[1] <= times[2]:
        raise PgSampleError("PG 统计刷新边界无效")
    if edge.target_oid <= 0 or edge.server_started_us <= 0:
        raise PgSampleError("缺少目标 OID 或实例启动代次")
    if any(not math.isfinite(value) or value < 0 for value in asdict(edge.counters).values()):
        raise PgSampleError("PG 统计计数为负")
    if edge.flushed_connections is not None and edge.flushed_connections < 0:
        raise PgSampleError("PG 刷新连接数无效")
    stmt = edge.statements
    if stmt is not None and (
        stmt.stats_reset_us <= 0 or any(
            not math.isfinite(value) or value < 0 for value in asdict(stmt).values()
        )
    ):
        raise PgSampleError("语句统计无效")


def pg_delta(before: PgEdge, after: PgEdge) -> PgDelta:
    _validate_edge(before)
    _validate_edge(after)
    if before.observed_at >= after.flush_started_at:
        raise PgSampleError("PG 统计窗重叠或逆序")
    if (before.target_oid, before.server_started_us, before.stats_reset_us) != (
        after.target_oid, after.server_started_us, after.stats_reset_us,
    ):
        raise PgSampleError("PG 目标变化、实例重启或统计重置")
    deltas = {
        name: value - getattr(before.counters, name)
        for name, value in asdict(after.counters).items()
    }
    if any(value < 0 for value in deltas.values()):
        raise PgSampleError("PG 计数倒退")
    left, right = before.statements, after.statements
    if left is None and right is None:
        return PgDelta(PgCounters(**deltas), None, None)
    if left is None or right is None or (
        left.stats_reset_us != right.stats_reset_us or left.dealloc != right.dealloc
        or left.tracking_plans != right.tracking_plans
    ):
        raise PgSampleError("语句统计缺侧、重置、淘汰或规划统计配置变化")
    if any(value < getattr(left, name) for name, value in asdict(right).items()):
        raise PgSampleError("语句统计倒退")
    return PgDelta(
        PgCounters(**deltas), right.calls - left.calls, right.total_exec_ms - left.total_exec_ms,
        statement_blocks=(right.shared_blks_hit - left.shared_blks_hit
                          + right.shared_blks_read - left.shared_blks_read),
        statement_plans=right.plans - left.plans if right.tracking_plans else None,
        server_plan_ms=right.total_plan_ms - left.total_plan_ms if right.tracking_plans else None,
        statement_temp_read=right.temp_blks_read - left.temp_blks_read,
        statement_temp_written=right.temp_blks_written - left.temp_blks_written,
        statement_wal_bytes=right.wal_bytes - left.wal_bytes,
    )


@dataclass(frozen=True, slots=True)
class PgWindow:
    before: PgEdge
    started_at: float
    finished_at: float
    after: PgEdge

    def delta(self) -> PgDelta:
        if not self.before.observed_at <= self.started_at < self.finished_at <= self.after.flush_started_at:
            raise PgSampleError("PG 统计窗未包围业务窗")
        return pg_delta(self.before, self.after)

    def calibrated_delta(self, *, expected_calls: int, explained_block_gap: int) -> PgDelta:
        """专项窗口只接受已核对的顶层调用（含刷新）和有独立证据的库级额外开销。"""
        delta = self.delta()
        if self.before.flushed_connections is None or self.after.flushed_connections is None:
            raise PgSampleError("缺少业务连接刷新或全部关池证据")
        if delta.statement_blocks is None or delta.server_plan_ms is None:
            raise PgSampleError("缺少顶层语句或规划统计")
        if expected_calls < self.after.flushed_connections or delta.statement_calls != expected_calls:
            raise PgSampleError("顶层语句调用与实发数量不符")
        gap = delta.counters.logical_blocks - delta.statement_blocks
        if explained_block_gap < 0 or gap != explained_block_gap:
            raise PgSampleError("库级与顶层语句逻辑块差额无法解释")
        return delta


async def _stat_db_row(conn: asyncpg.Connection, target: PgTarget) -> asyncpg.Record:
    row = await conn.fetchrow(
        """
        SELECT xact_commit, xact_rollback, blks_read, blks_hit,
               tup_returned, tup_fetched, tup_inserted, tup_updated, tup_deleted,
               temp_bytes, deadlocks, (extract(epoch FROM stats_reset) * 1000000)::bigint AS reset_us,
               pg_wal_lsn_diff(CASE WHEN pg_is_in_recovery() THEN pg_last_wal_replay_lsn()
                                    ELSE pg_current_wal_lsn() END, '0/0')::bigint AS wal_instance_bytes
          FROM pg_stat_database
         WHERE datname = $1 AND datid = $2 AND current_setting('track_counts') = 'on'
           AND (extract(epoch FROM pg_postmaster_start_time()) * 1000000)::bigint = $3
        """,
        target.name, target.oid, target.server_started_us,
    )
    if row is None or row["wal_instance_bytes"] is None:
        raise PgSampleError("目标库统计缺失或实例已变更")
    return row


_STATEMENTS_UNAVAILABLE = (
    asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError, asyncpg.InsufficientPrivilegeError,
    asyncpg.ObjectNotInPrerequisiteStateError,
)


async def _stat_statements_calls(
    conn: asyncpg.Connection, target_oid: int,
) -> StatementTotals | None:
    if not await conn.fetchval("SELECT to_regclass('pg_stat_statements_info') IS NOT NULL"):
        return None
    try:
        row = await conn.fetchrow(
            """
            SELECT COALESCE(sum(s.calls), 0)::bigint AS calls,
                   COALESCE(sum(s.total_exec_time::numeric), 0)::float AS total_exec_ms,
                   COALESCE(sum(s.plans), 0)::bigint AS plans,
                   COALESCE(sum(s.total_plan_time::numeric), 0)::float AS total_plan_ms,
                   COALESCE(sum(s.shared_blks_hit), 0)::bigint AS shared_blks_hit,
                   COALESCE(sum(s.shared_blks_read), 0)::bigint AS shared_blks_read,
                   COALESCE(sum(s.temp_blks_read), 0)::bigint AS temp_blks_read,
                   COALESCE(sum(s.temp_blks_written), 0)::bigint AS temp_blks_written,
                   COALESCE(sum(s.wal_bytes), 0)::bigint AS wal_bytes,
                   current_setting('pg_stat_statements.track_planning') = 'on' AS tracking_plans,
                   (extract(epoch FROM i.stats_reset) * 1000000)::bigint AS stats_reset_us, i.dealloc
              FROM pg_stat_statements_info i
              LEFT JOIN pg_stat_statements(false) s ON s.dbid = $1 AND s.toplevel
             GROUP BY i.stats_reset, i.dealloc
            """,
            target_oid,
        )
    except _STATEMENTS_UNAVAILABLE:
        return None
    if row is None:
        raise PgSampleError("语句统计缺少代次")
    return StatementTotals(**dict(row))


# 无法控制业务连接时只作诊断，延迟读取不能证明业务后端已刷新。
STATS_FLUSH_SEC = 1.1


@dataclass(frozen=True, slots=True)
class PgMonitor:
    connection: asyncpg.Connection
    target: PgTarget

    async def counters(self) -> asyncpg.Record:
        return await _stat_db_row(self.connection, self.target)

    async def _idle_clients(self, expected: set[int]) -> dict[int, int]:
        rows = await self.connection.fetch(
            "SELECT pid, state, backend_type, "
            "(extract(epoch FROM state_change) * 1000000)::bigint AS changed_us "
            "FROM pg_stat_activity WHERE datid = $1 AND datname = $2",
            self.target.oid, self.target.name,
        )
        if {r["pid"] for r in rows} != expected:
            raise PgSampleError("目标库有未覆盖的业务连接或后台进程")
        if any(r["state"] != "idle" or r["backend_type"] != "client backend" for r in rows):
            raise PgSampleError("统计边界仍有活跃业务或未提交事务")
        return {int(r["pid"]): int(r["changed_us"]) for r in rows}

    async def _flush_clients(self, clients: Sequence[asyncpg.Connection]) -> dict[int, int]:
        if any(c.is_closed() or c.is_in_transaction() for c in clients):
            raise PgSampleError("刷新要求已归还的空闲业务连接")
        pids = {c.get_server_pid() for c in clients}
        if len(pids) != len(clients):
            raise PgSampleError("同一业务连接重复登记")
        await self._idle_clients(pids)
        # 强制刷新只对发起它的后端有效。此条顶层语句本身也计入校准调用数。
        for client in clients:
            row = await client.fetchrow(
                "SELECT pg_stat_force_next_flush(), pg_backend_pid() AS pid, current_database() AS db, "
                "(extract(epoch FROM pg_postmaster_start_time()) * 1000000)::bigint AS started_us"
            )
            if row is None or (
                row["db"], row["pid"], row["started_us"]
            ) != (self.target.name, client.get_server_pid(), self.target.server_started_us):
                raise PgSampleError("刷新连接与目标数据库或实例不符")
        return await self._idle_clients(pids)

    async def edge(self, *, business_connections: Sequence[asyncpg.Connection] | None = None) -> PgEdge:
        """专项采集传全部业务连接；全部关池传空序列。省略只作诊断。"""
        start = time.monotonic()
        clients = None
        if business_connections is None:
            await asyncio.sleep(STATS_FLUSH_SEC)
        else:
            clients = await self._flush_clients(business_connections)
        flushed_at = time.monotonic()
        values = dict(await self.counters())
        reset_us = values.pop("reset_us")
        statements = await _stat_statements_calls(self.connection, self.target.oid)
        if clients is not None and await self._idle_clients(set(clients)) != clients:
            raise PgSampleError("采样期间业务连接活动导致错窗")
        return PgEdge(
            self.target.oid, self.target.server_started_us, reset_us, start, flushed_at,
            time.monotonic(), PgCounters(**values), statements,
            flushed_connections=None if clients is None else len(clients),
        )

    async def idle_transactions(self, limit: int | None) -> tuple[tuple[str, float], ...]:
        rows = await self.connection.fetch(
            "SELECT query_id, extract(epoch FROM (clock_timestamp() - xact_start)) AS age "
            "FROM pg_stat_activity WHERE datname = $1 AND datid = $2 "
            "AND state LIKE 'idle in transaction%' ORDER BY xact_start LIMIT $3",
            self.target.name, self.target.oid, limit,
        )
        return tuple((str(row["query_id"]), float(row["age"])) for row in rows)


async def _show_database_stats(monitor: PgMonitor, sample_sec: float) -> None:
    _print_section("目标库累计统计与实时增量，WAL 为实例级")
    first = await monitor.edge()
    print(f"before={first}")
    if sample_sec <= 0:
        return
    started = time.monotonic()
    await asyncio.sleep(sample_sec)
    finished = time.monotonic()
    second = await monitor.edge()
    print(f"after={second} business_start={started} business_end={finished}")
    delta = PgWindow(first, started, finished, second).delta()
    seconds = second.observed_at - first.observed_at
    print(
        f"采样 {seconds:.3f}s/速率: "
        + " ".join(f"{key}/s={value / seconds:.2f}" for key, value in asdict(delta.counters).items())
    )
    print(f"{delta.statement_source} calls={delta.statement_calls} exec_ms={delta.server_exec_ms}")


async def _show_tables(conn: asyncpg.Connection) -> None:
    _print_section("表规模与行统计（runtime/task/control，按总大小排序 Top 50）")
    rows = await conn.fetch(
        """
        SELECT n.nspname AS schema,
               c.relname AS name,
               COALESCE(s.n_live_tup, 0)::bigint AS live_tup,
               COALESCE(s.n_dead_tup, 0)::bigint AS dead_tup,
               COALESCE(s.n_tup_ins, 0)::bigint AS ins,
               COALESCE(s.n_tup_upd, 0)::bigint AS upd,
               COALESCE(s.n_tup_hot_upd, 0)::bigint AS hot_upd,
               COALESCE(s.n_tup_del, 0)::bigint AS del,
               COALESCE(s.seq_scan, 0)::bigint AS seq_scan,
               COALESCE(s.seq_tup_read, 0)::bigint AS seq_tup_read,
               COALESCE(s.idx_scan, 0)::bigint AS idx_scan,
               pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size,
               pg_size_pretty(pg_relation_size(c.oid)) AS heap_size,
               pg_size_pretty(pg_indexes_size(c.oid)) AS index_size,
               COALESCE(array_to_string(c.reloptions, ','), '') AS reloptions,
               COALESCE(s.last_autovacuum::text, '') AS last_autovacuum,
               COALESCE(s.last_analyze::text, '') AS last_analyze
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
          LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
         WHERE n.nspname IN ('runtime', 'task', 'control') AND c.relkind = 'r'
         ORDER BY pg_total_relation_size(c.oid) DESC
         LIMIT 50
        """
    )
    for r in rows:
        print(
            f"  {r['schema']}.{r['name']} size={r['total_size']} heap={r['heap_size']} idx={r['index_size']} "
            f"live={r['live_tup']} dead={r['dead_tup']} ins={r['ins']} upd={r['upd']} "
            f"hot_upd={r['hot_upd']} del={r['del']} seq_scan={r['seq_scan']} "
            f"seq_rows={r['seq_tup_read']} idx_scan={r['idx_scan']} "
            f"reloptions={r['reloptions'] or '-'}"
        )
    # 关键表即使未进 Top 50 也输出一行存在性/大小，避免小表（如模型 live 表）被漏看。
    known = {(str(r['schema']), str(r['name'])) for r in rows}
    missing_keys = [
        (schema, table) for schema, table in KEY_TABLES if (schema, table) not in known
    ]
    if missing_keys:
        print("  关键表（未进入 Top 50）：")
        for schema, table in missing_keys:
            key_row = await conn.fetchrow(
                """
                SELECT COALESCE(s.n_live_tup, 0)::bigint AS live_tup,
                       COALESCE(s.seq_scan, 0)::bigint AS seq_scan,
                       pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size,
                       COALESCE(array_to_string(c.reloptions, ','), '') AS reloptions
                  FROM pg_class c
                  JOIN pg_namespace n ON n.oid = c.relnamespace
                  LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
                 WHERE n.nspname = $1 AND c.relname = $2 AND c.relkind = 'r'
                """,
                schema,
                table,
            )
            if key_row is None:
                print(f"    {schema}.{table}: absent")
            else:
                print(
                    f"    {schema}.{table}: size={key_row['total_size']} "
                    f"live={key_row['live_tup']} seq_scan={key_row['seq_scan']} "
                    f"reloptions={key_row['reloptions'] or '-'}"
                )


async def _show_snapshot_duplicates(conn: asyncpg.Connection) -> None:
    _print_section("RuntimeSnapshot content_hash 重复率与体积")
    try:
        row = await conn.fetchrow(
            """
            SELECT count(*)::bigint AS total_rows,
                   count(DISTINCT content_hash)::bigint AS distinct_hashes,
                   (count(*) - count(DISTINCT content_hash))::bigint AS redundant_rows
              FROM runtime.runtime_snapshot
             WHERE is_deleted = false
            """
        )
        sizes = await conn.fetchrow(
            """
            SELECT pg_total_relation_size(c.oid)::bigint AS total_bytes,
                   pg_relation_size(c.oid)::bigint AS heap_bytes,
                   pg_indexes_size(c.oid)::bigint AS index_bytes,
                   CASE WHEN c.reltoastrelid = 0 THEN 0
                        ELSE pg_relation_size(c.reltoastrelid)::bigint END AS toast_bytes
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'runtime' AND c.relname = 'runtime_snapshot'
            """
        )
        total = int(row["total_rows"] or 0)
        distinct = int(row["distinct_hashes"] or 0)
        redundant = int(row["redundant_rows"] or 0)
        redundant_pct = (redundant / total * 100.0) if total else 0.0
        print(
            f"非软删行 total={total} distinct_content_hash={distinct} "
            f"redundant={redundant} redundant_pct={redundant_pct:.1f}%"
        )
        if sizes is not None:
            total_bytes = int(sizes["total_bytes"] or 0)
            avg = (total_bytes / total) if total else 0.0
            print(
                f"size: total={_fmt_size(sizes['total_bytes'])} "
                f"heap={_fmt_size(sizes['heap_bytes'])} "
                f"idx={_fmt_size(sizes['index_bytes'])} "
                f"toast={_fmt_size(sizes['toast_bytes'])} "
                f"avg_total_bytes_per_row={avg:.0f}"
            )
            if redundant > 0 and total > 0:
                est_saving = int(total_bytes * redundant / total)
                print(
                    f"按平均行大小粗估可去掉的重复行体积 ≈ {est_saving} bytes "
                    f"({est_saving / 1024 / 1024:.2f} MB)"
                )
        groups = await conn.fetch(
            """
            SELECT content_hash, count(*)::int AS copies,
                   min(create_time)::text AS first_seen,
                   max(create_time)::text AS last_seen
              FROM runtime.runtime_snapshot
             WHERE is_deleted = false
             GROUP BY content_hash
            HAVING count(*) > 1
             ORDER BY copies DESC, content_hash
             LIMIT 10
            """
        )
        if groups:
            print("重复最多的 content_hash Top 10:")
            for group in groups:
                print(
                    f"  copies={group['copies']} hash={str(group['content_hash'])[:24]}... "
                    f"first={group['first_seen']} last={group['last_seen']}"
                )
        else:
            print("没有重复的 content_hash（同配置多 Run 未共享快照内容）")
    except Exception as exc:  # noqa: BLE001
        print(f"snapshot 重复率查询不可用：{_safe_error(exc)}")


async def _show_indexes(conn: asyncpg.Connection) -> None:
    _print_section("关键表索引与扫描次数")
    rows = await conn.fetch(
        """
        SELECT i.schemaname, i.tablename, i.indexname,
               COALESCE(s.idx_scan, 0)::bigint AS idx_scan,
               CASE WHEN s.indexrelid IS NULL THEN 'n/a'
                    ELSE pg_size_pretty(pg_relation_size(s.indexrelid)) END AS size
          FROM pg_indexes i
          LEFT JOIN pg_stat_user_indexes s
            ON s.schemaname = i.schemaname AND s.relname = i.tablename
           AND s.indexrelname = i.indexname
         WHERE (i.schemaname, i.tablename) IN (SELECT * FROM unnest($1::text[], $2::text[]))
         ORDER BY i.schemaname, i.tablename, i.indexname
        """,
        [schema for schema, _ in KEY_TABLES], [table for _, table in KEY_TABLES],
    )
    for r in rows:
        print(
            f"  {r['schemaname']}.{r['tablename']}.{r['indexname']} "
            f"scan={r['idx_scan']} size={r['size']}"
        )
    invalid = await conn.fetch(
        """
        SELECT n.nspname, c.relname AS index_name, t.relname AS table_name
          FROM pg_index i
          JOIN pg_class c ON c.oid = i.indexrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
          JOIN pg_class t ON t.oid = i.indrelid
         WHERE n.nspname IN ('runtime', 'task', 'control')
           AND (NOT i.indisvalid OR NOT i.indisready)
        """
    )
    print("  invalid indexes: " + (", ".join(f"{r['nspname']}.{r['index_name']}" for r in invalid) or "none"))


async def _show_schema_markers(conn: asyncpg.Connection) -> None:
    _print_section("迁移版本与关键表/列存在性")
    try:
        versions = await conn.fetch("SELECT version_num FROM alembic_version ORDER BY version_num")
        print("alembic_version: " + (", ".join(str(r["version_num"]) for r in versions) or "(empty)"))
    except Exception as exc:  # noqa: BLE001
        print(f"alembic_version unavailable: {_safe_error(exc)}")
    present = {}
    for qualified in PRESENCE_CHECKS:
        present[qualified] = await conn.fetchval("SELECT to_regclass($1)::text", qualified)
    print(
        "tables: "
        + ", ".join(f"{name}={'present' if present[name] else 'absent'}" for name in PRESENCE_CHECKS)
    )
    rows = await conn.fetch(
        """
        SELECT table_schema, table_name, column_name
          FROM information_schema.columns
         WHERE table_schema IN ('runtime', 'task')
         ORDER BY table_schema, table_name, ordinal_position
        """
    )
    columns = {(r["table_schema"], r["table_name"], r["column_name"]) for r in rows}
    print("selected columns:")
    for schema, table, column in KEY_COLUMNS:
        exists = (schema, table, column) in columns
        print(f"  {schema}.{table}.{column}={'present' if exists else 'absent'}")


async def top_statements(
    monitor: PgMonitor, *, limit: int, order_by: str,
) -> list[asyncpg.Record] | None:
    try:
        rows = await monitor.connection.fetch(
            """
            SELECT queryid, calls, plans, total_plan_time, total_exec_time, mean_exec_time, rows,
                   shared_blks_read, shared_blks_hit, temp_blks_read, temp_blks_written, wal_bytes
              FROM pg_stat_statements(false)
             WHERE dbid = $1 AND toplevel
             ORDER BY CASE WHEN $2::text = 'total' THEN total_exec_time ELSE calls END DESC
             LIMIT $3
            """,
            monitor.target.oid, order_by, limit,
        )
    except _STATEMENTS_UNAVAILABLE:
        return None
    return list(rows)


async def _show_statements(monitor: PgMonitor) -> None:
    _print_section("pg_stat_statements Top SQL（仅指纹）")
    for order_by, title in (("total", "按 total_exec_time"), ("calls", "按 calls")):
        rows = await top_statements(monitor, limit=25, order_by=order_by)
        if rows is None:
            print(f"{title}: pg_stat_statements 不可用或无权限，需另采全进程计数与客户端耗时")
            return
        print(f"--- {title} ---")
        for r in rows:
            print(
                f"  queryid={r['queryid']} calls={r['calls']} total_ms={r['total_exec_time']:.1f} "
                f"mean_ms={r['mean_exec_time']:.2f} rows={r['rows']} "
                f"blks_read={r['shared_blks_read']} blks_hit={r['shared_blks_hit']} "
                f"statement_wal_bytes={r['wal_bytes']}"
            )


async def _run(database_url: str, sample_sec: float, monitor_database: str = "postgres") -> int:
    try:
        print("PostgreSQL 只读探针（default_transaction_read_only=on，statement_timeout=5s）")
        async with pg_monitor(database_url, monitor_database) as monitor:
            await _show_activity(monitor)
            await _show_database_stats(monitor, sample_sec)
            await _show_statements(monitor)
        # 业务表、索引及迁移检查独立于计量窗。
        async with pg_connection(database_url) as conn:
            await _show_identity(conn)
            await _show_settings(conn)
            await _show_extensions(conn)
            await _show_replication(conn)
            await _show_tables(conn)
            await _show_snapshot_duplicates(conn)
            await _show_indexes(conn)
            await _show_schema_markers(conn)
        return 0
    except Exception as exc:
        print(f"[FAIL] 探针执行异常：{_safe_error(exc)}")
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读探测 Pod 内 PostgreSQL 环境")
    parser.add_argument("--database-url", default=None, help="覆盖 DATABASE_URL")
    parser.add_argument("--monitor-database", default="postgres", help="同实例的独立监控库")
    parser.add_argument("--sample-sec", type=float, default=5.0, help="空闲/统计采样秒数（0 关闭）")
    args = parser.parse_args(argv)
    database_url = args.database_url or os.environ.get("DATABASE_URL", "")
    if not database_url:
        print("缺少 DATABASE_URL（也可用 --database-url 指定）", file=sys.stderr)
        return 2
    return asyncio.run(_run(database_url, arg_sample(args.sample_sec), args.monitor_database))


def arg_sample(value: float) -> float:
    if not math.isfinite(value) or value < 0:
        raise SystemExit("--sample-sec 不能为负")
    return value


if __name__ == "__main__":
    raise SystemExit(main())
