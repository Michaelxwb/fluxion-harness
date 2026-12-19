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
8) pg_stat_statements Top SQL（按总耗时与 calls，自动兼容不同 PG 版本列）。

用法（Pod 内，无需仓库路径）：
    python3 probe_runtime_pg.py
    python3 probe_runtime_pg.py --sample-sec 10
    python3 probe_runtime_pg.py --database-url 'postgresql://...'
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from urllib.parse import urlsplit

try:
    import asyncpg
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
    "pg_stat_statements.max",
    "listen_addresses",
    "port",
    "max_replication_slots",
    "max_wal_senders",
    "archive_mode",
    "archive_command",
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


def _safe_error(exc: BaseException, password: str | None) -> str:
    message = f"{type(exc).__name__}: {exc}"
    if password:
        message = message.replace(password, "***")
    return message[:600]


def _password_of(dsn: str) -> str | None:
    try:
        parts = urlsplit(dsn)
        return parts.password
    except ValueError:
        return None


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
               current_database() AS database,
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


async def _show_activity(conn: asyncpg.Connection) -> None:
    _print_section("连接与活动会话（当前库）")
    row = await conn.fetchrow(
        """
        SELECT
            count(*) FILTER (WHERE state = 'active') AS active,
            count(*) FILTER (WHERE state LIKE 'idle in transaction%') AS idle_in_tx,
            count(*) FILTER (WHERE wait_event_type = 'Lock') AS lock_wait,
            max(EXTRACT(EPOCH FROM (now() - xact_start)))
                FILTER (WHERE xact_start IS NOT NULL AND state <> 'idle') AS max_xact_age_s
          FROM pg_stat_activity
         WHERE datname = current_database() AND pid <> pg_backend_pid()
        """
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
         WHERE datname = current_database() AND pid <> pg_backend_pid()
        """
    )
    if backend is not None:
        print(
            f"backend_start: min={backend['min_backend_start']} "
            f"max={backend['max_backend_start']}"
        )
    rows = await conn.fetch(
        """
        SELECT COALESCE(state, '<null>') AS state,
               COALESCE(wait_event_type, '') AS wait_type,
               COALESCE(wait_event, '') AS wait_event,
               count(*)::int AS n
          FROM pg_stat_activity
         WHERE datname = current_database() AND pid <> pg_backend_pid()
         GROUP BY 1,2,3
         ORDER BY n DESC
         LIMIT 20
        """
    )
    for r in rows:
        print(f"  state={r['state']} wait={r['wait_type']}/{r['wait_event']} count={r['n']}")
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
         WHERE datname = current_database() AND pid <> pg_backend_pid()
           AND (xact_start IS NOT NULL OR state = 'active')
         ORDER BY xact_start NULLS LAST, query_start NULLS LAST
         LIMIT 10
        """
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
        print(f"  pg_stat_replication unavailable: {_safe_error(exc, None)}")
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
        print(f"  pg_stat_wal unavailable: {_safe_error(exc, None)}")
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
        print(f"  pg_stat_io unavailable: {_safe_error(exc, None)}")


async def _stat_db_row(conn: asyncpg.Connection) -> dict[str, object]:
    row = await conn.fetchrow(
        """
        SELECT xact_commit, xact_rollback, blks_read, blks_hit,
               tup_returned, tup_fetched, tup_inserted, tup_updated, tup_deleted,
               temp_bytes, deadlocks, stats_reset
          FROM pg_stat_database
         WHERE datname = current_database()
        """
    )
    if row is None:
        raise RuntimeError("pg_stat_database row missing")
    return dict(row)


async def _stat_statements_calls(conn: asyncpg.Connection) -> tuple[int, float] | None:
    try:
        row = await conn.fetchrow(
            """
            SELECT COALESCE(SUM(calls), 0)::bigint AS calls,
                   COALESCE(SUM(total_exec_time), 0)::float AS total_ms
              FROM pg_stat_statements
             WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
            """
        )
    except Exception:  # noqa: BLE001
        try:
            row = await conn.fetchrow(
                """
                SELECT COALESCE(SUM(calls), 0)::bigint AS calls,
                       COALESCE(SUM(total_time), 0)::float AS total_ms
                  FROM pg_stat_statements
                 WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
                """
            )
        except Exception:  # noqa: BLE001
            return None
    if row is None:
        return None
    return int(row["calls"] or 0), float(row["total_ms"] or 0.0)


async def _show_database_stats(conn: asyncpg.Connection, sample_sec: float) -> None:
    _print_section("数据库累计统计与实时增量")
    first = await _stat_db_row(conn)
    print(
        f"累计: xact_commit={first['xact_commit']} xact_rollback={first['xact_rollback']} "
        f"blks_read={first['blks_read']} blks_hit={first['blks_hit']} "
        f"tup_returned={first['tup_returned']} tup_fetched={first['tup_fetched']} "
        f"tup_inserted={first['tup_inserted']} tup_updated={first['tup_updated']} "
        f"tup_deleted={first['tup_deleted']} temp_bytes={first['temp_bytes']} "
        f"deadlocks={first['deadlocks']} stats_reset={first['stats_reset']}"
    )
    if sample_sec <= 0:
        return
    calls_first = await _stat_statements_calls(conn)
    await asyncio.sleep(sample_sec)
    second = await _stat_db_row(conn)
    calls_second = await _stat_statements_calls(conn)
    seconds = sample_sec
    deltas = {
        key: int(second[key] or 0) - int(first[key] or 0)
        for key in (
            "xact_commit",
            "xact_rollback",
            "blks_read",
            "blks_hit",
            "tup_returned",
            "tup_fetched",
            "tup_inserted",
            "tup_updated",
            "tup_deleted",
            "temp_bytes",
        )
    }
    print(
        f"采样 {seconds:.1f}s/速率: "
        + " ".join(f"{key}/s={deltas[key] / seconds:.2f}" for key in deltas)
    )
    if calls_first is not None and calls_second is not None:
        calls = calls_second[0] - calls_first[0]
        ms = calls_second[1] - calls_first[1]
        print(
            f"pg_stat_statements 增量: calls={calls} calls/s={calls / seconds:.2f} "
            f"exec_ms/s={ms / seconds:.2f}"
        )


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
        print(f"snapshot 重复率查询不可用：{_safe_error(exc, None)}")


async def _show_indexes(conn: asyncpg.Connection) -> None:
    _print_section("关键表索引与扫描次数")
    schema_tables = ", ".join(f"('{schema}', '{table}')" for schema, table in KEY_TABLES)
    rows = await conn.fetch(
        f"""
        SELECT i.schemaname, i.tablename, i.indexname, i.indexdef,
               COALESCE(s.idx_scan, 0)::bigint AS idx_scan,
               CASE WHEN s.indexrelid IS NULL THEN 'n/a'
                    ELSE pg_size_pretty(pg_relation_size(s.indexrelid)) END AS size
          FROM pg_indexes i
          LEFT JOIN pg_stat_user_indexes s
            ON s.schemaname = i.schemaname AND s.relname = i.tablename
           AND s.indexrelname = i.indexname
         WHERE (i.schemaname, i.tablename) IN ({schema_tables})
         ORDER BY i.schemaname, i.tablename, i.indexname
        """
    )
    for r in rows:
        print(
            f"  {r['schemaname']}.{r['tablename']}.{r['indexname']} "
            f"scan={r['idx_scan']} size={r['size']} :: {r['indexdef']}"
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
        print(f"alembic_version unavailable: {_safe_error(exc, None)}")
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


async def _top_statements(
    conn: asyncpg.Connection, *, limit: int, order_by: str
) -> list[asyncpg.Record] | None:
    order = "total_exec_time" if order_by == "total" else "calls"
    queries = [
        f"""
        SELECT queryid, left(regexp_replace(query, E'[\\n\\r\\t]+', ' ', 'g'), 180) AS query,
               calls, round(total_exec_time::numeric, 1) AS total_ms,
               round(mean_exec_time::numeric, 2) AS mean_ms, rows,
               shared_blks_read, shared_blks_hit, wal_bytes
          FROM pg_stat_statements
         WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
         ORDER BY {order} DESC
         LIMIT $1
        """,
        f"""
        SELECT queryid, left(regexp_replace(query, E'[\\n\\r\\t]+', ' ', 'g'), 180) AS query,
               calls, round(total_exec_time::numeric, 1) AS total_ms,
               round(mean_exec_time::numeric, 2) AS mean_ms, rows,
               shared_blks_read, shared_blks_hit
          FROM pg_stat_statements
         WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
         ORDER BY {order} DESC
         LIMIT $1
        """,
        f"""
        SELECT queryid, left(regexp_replace(query, E'[\\n\\r\\t]+', ' ', 'g'), 180) AS query,
               calls, round(total_time::numeric, 1) AS total_ms,
               round(mean_time::numeric, 2) AS mean_ms, rows,
               shared_blks_read, shared_blks_hit
          FROM pg_stat_statements
         WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
         ORDER BY {order} DESC
         LIMIT $1
        """,
    ]
    for sql in queries:
        try:
            return list(await conn.fetch(sql, limit))
        except Exception:  # noqa: BLE001
            continue
    return None


async def _show_statements(conn: asyncpg.Connection) -> None:
    _print_section("pg_stat_statements Top SQL")
    try:
        info = await conn.fetchrow("SELECT stats_reset FROM pg_stat_statements_info")
        if info is not None:
            print(f"stats_reset={info['stats_reset']}")
    except Exception:  # noqa: BLE001
        pass
    for order_by, title in (("total", "按 total_exec_time"), ("calls", "按 calls")):
        rows = await _top_statements(conn, limit=25, order_by=order_by)
        if rows is None:
            print(f"{title}: pg_stat_statements 不可用或无权限")
            return
        print(f"--- {title} ---")
        for r in rows:
            wal = f" wal_bytes={r['wal_bytes']}" if "wal_bytes" in r.keys() else ""
            print(
                f"  calls={r['calls']} total_ms={r['total_ms']} mean_ms={r['mean_ms']} "
                f"rows={r['rows']} blks_read={r['shared_blks_read']} "
                f"blks_hit={r['shared_blks_hit']}{wal} :: {r['query']}"
            )


async def _run(database_url: str, sample_sec: float) -> int:
    dsn = _norm_url(database_url)
    password = _password_of(dsn)
    conn: asyncpg.Connection | None = None
    try:
        conn = await asyncpg.connect(
            dsn=dsn,
            timeout=5,
            command_timeout=15,
            server_settings={
                "default_transaction_read_only": "on",
                "statement_timeout": "5000",
                "application_name": "muad_pg_probe",
            },
        )
        print("PostgreSQL 只读探针（default_transaction_read_only=on，statement_timeout=5s）")
        await _show_identity(conn)
        await _show_settings(conn)
        await _show_extensions(conn)
        await _show_activity(conn)
        await _show_replication(conn)
        await _show_database_stats(conn, sample_sec)
        await _show_tables(conn)
        await _show_snapshot_duplicates(conn)
        await _show_indexes(conn)
        await _show_schema_markers(conn)
        await _show_statements(conn)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 探针执行异常：{_safe_error(exc, password)}")
        return 1
    finally:
        if conn is not None:
            await conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读探测 Pod 内 PostgreSQL 环境")
    parser.add_argument("--database-url", default=None, help="覆盖 DATABASE_URL")
    parser.add_argument("--sample-sec", type=float, default=5.0, help="空闲/统计采样秒数（0 关闭）")
    args = parser.parse_args(argv)
    database_url = args.database_url or os.environ.get("DATABASE_URL", "")
    if not database_url:
        print("缺少 DATABASE_URL（也可用 --database-url 指定）", file=sys.stderr)
        return 2
    return asyncio.run(_run(database_url, arg_sample(args.sample_sec)))


def arg_sample(value: float) -> float:
    if value < 0:
        raise SystemExit("--sample-sec 不能为负")
    return value


if __name__ == "__main__":
    raise SystemExit(main())
