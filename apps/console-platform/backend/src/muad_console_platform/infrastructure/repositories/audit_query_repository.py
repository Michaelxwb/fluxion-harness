"""审计列表/详情的查询期聚合投影（设计 §3.3「审计聚合投影」）。

不建宽表、不做物化视图：查询时把 `control.config_audit_log` 与
`runtime.{tool_call_audit,egress_audit,model_invocation_audit}` UNION ALL 到同一字段集，
操作视图再 UNION `runtime.run_record` 与 `task.task_execution` 操作行；Actor/Agent 名称在同一 SQL 内 JOIN 补齐
（一次往返，不做逐行关联查询）。导出与详情固定只用四表事件投影，不受列表视图影响。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import String, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

# 投影字段集：与设计 §3.3「审计聚合投影」的统一字段一一对应。
PROJECTED_COLUMNS = (
    "audit_id",
    "audit_type",
    "resource_type",
    "resource_id",
    "actor_user_id",
    "actor_name",
    "agent_id",
    "agent_name",
    "action",
    "result_status",
    "trace_id",
    "target",
    "occurred_at",
    "started_at",
    "finished_at",
    "latency_ms",
    "run_id",
    "task_id",
)

#: 操作摘要和逐请求业务追踪号仅用于列表视图。
LIST_COLUMNS = (*PROJECTED_COLUMNS, "summary", "business_trace_id")

# 每列位置与 PROJECTED_COLUMNS 严格一一对应：只有第一条 SELECT 起名，其余按位置对齐。
# TOOL/EGRESS/MODEL 三表不冗余 trace_id：先按 task_id 取 task_event，否则回落 run_record。
_EVENT_PROJECTION_SQL = """
SELECT
    c.id AS audit_id,
    'CONFIG' AS audit_type,
    c.resource_type AS resource_type,
    c.resource_id::text AS resource_id,
    c.actor_user_id AS actor_user_id,
    acct.display_name AS actor_name,
    NULL::uuid AS agent_id,
    NULL::text AS agent_name,
    c.action AS action,
    'SUCCESS' AS result_status,
    c.trace_id AS trace_id,
    CASE
        WHEN c.resource_type = 'MEMORY_EXPERIENCE'
             AND c.after_json ? 'experience_key'
            THEN c.resource_type || '/' || (c.after_json->>'experience_key')
                 || COALESCE(' / ' || (c.after_json->>'user_id'), '')
        WHEN c.resource_type = 'LEARNING_FAMILY'
             AND c.after_json ? 'family'
            THEN c.resource_type || '/' || (c.after_json->>'family')
        ELSE c.resource_type || '/' || c.resource_id::text
    END AS target,
    c.create_time AS occurred_at,
    c.create_time AS started_at,
    NULL::timestamptz AS finished_at,
    NULL::bigint AS latency_ms,
    NULL::uuid AS run_id,
    NULL::uuid AS task_id,
    NULL::text AS summary,
    NULL::uuid AS business_trace_id
  FROM control.config_audit_log c
  LEFT JOIN control.console_account acct ON acct.id = c.actor_user_id
 WHERE c.tenant_id = :tenant_id
   AND c.is_deleted = false

UNION ALL

SELECT
    t.id,
    'TOOL',
    'TOOL',
    COALESCE(t.run_id, t.task_id)::text,
    COALESCE(r.user_id, tx.actor_user_id),
    pu.display_name,
    COALESCE(r.agent_id, tx.agent_id),
    ad.name,
    t.tool_name,
    CASE
        WHEN t.status IN ('OK', 'SUCCEEDED', 'SUCCESS') THEN 'SUCCESS'
        WHEN t.status IN ('ERROR', 'FAILED') THEN 'FAILED'
        ELSE t.status
    END,
    CASE WHEN t.task_id IS NULL THEN r.trace_id ELSE COALESCE(tx.trace_id, ev.trace_id) END,
    t.tool_name,
    t.create_time,
    t.start_time,
    t.end_time,
    t.latency_ms,
    t.run_id,
    t.task_id,
    NULL::text,
    NULL::uuid
  FROM runtime.tool_call_audit t
  LEFT JOIN runtime.run_record r ON r.id = t.run_id
  LEFT JOIN task.task_execution tx ON tx.id = t.task_id AND tx.tenant_id = t.tenant_id
  LEFT JOIN LATERAL (
      SELECT e.trace_id
        FROM task.task_event e
       WHERE e.entity_type = 'EXECUTION'
         AND e.entity_id = t.task_id AND e.tenant_id = t.tenant_id
         AND NOT e.is_deleted AND NULLIF(e.trace_id, '') IS NOT NULL AND tx.trace_id IS NULL
       ORDER BY e.seq
       LIMIT 1
  ) ev ON true
  LEFT JOIN control.platform_user pu ON pu.id = COALESCE(r.user_id, tx.actor_user_id)
  LEFT JOIN control.agent_definition ad ON ad.id = COALESCE(r.agent_id, tx.agent_id)
 WHERE t.tenant_id = :tenant_id
   AND t.is_deleted = false

UNION ALL

SELECT
    g.id,
    'EGRESS',
    g.target_type,
    COALESCE(g.platform_id::text, g.target),
    g.user_id,
    pu.display_name,
    COALESCE(r.agent_id, tx.agent_id),
    ad.name,
    COALESCE(NULLIF(g.operation, ''), g.target),
    CASE
        WHEN g.result_status IN ('OK', 'SUCCEEDED', 'SUCCESS', 'COMPLETED') THEN 'SUCCESS'
        WHEN g.result_status IN ('ERROR', 'FAILED') THEN 'FAILED'
        ELSE g.result_status
    END,
    CASE WHEN g.task_id IS NULL THEN r.trace_id ELSE COALESCE(tx.trace_id, ev.trace_id) END,
    g.target,
    g.create_time,
    g.create_time,
    NULL::timestamptz,
    g.latency_ms,
    g.run_id,
    g.task_id,
    NULL::text,
    g.business_trace_id
  FROM runtime.egress_audit g
  LEFT JOIN runtime.run_record r ON r.id = g.run_id
  LEFT JOIN task.task_execution tx ON tx.id = g.task_id AND tx.tenant_id = g.tenant_id
  LEFT JOIN LATERAL (
      SELECT e.trace_id
        FROM task.task_event e
       WHERE e.entity_type = 'EXECUTION'
         AND e.entity_id = g.task_id AND e.tenant_id = g.tenant_id
         AND NOT e.is_deleted AND NULLIF(e.trace_id, '') IS NOT NULL AND tx.trace_id IS NULL
       ORDER BY e.seq
       LIMIT 1
  ) ev ON true
  LEFT JOIN control.platform_user pu ON pu.id = g.user_id
  LEFT JOIN control.agent_definition ad ON ad.id = COALESCE(r.agent_id, tx.agent_id)
 WHERE g.tenant_id = :tenant_id
   AND g.is_deleted = false

UNION ALL

SELECT
    m.id,
    'MODEL',
    'MODEL',
    COALESCE(m.run_id, m.task_id)::text,
    COALESCE(r.user_id, tx.actor_user_id),
    pu.display_name,
    COALESCE(r.agent_id, tx.agent_id),
    ad.name,
    m.provider || '/' || m.model,
    CASE
        WHEN m.status IN ('OK', 'SUCCEEDED', 'SUCCESS') THEN 'SUCCESS'
        WHEN m.status IN ('ERROR', 'FAILED') THEN 'FAILED'
        ELSE m.status
    END,
    CASE WHEN m.task_id IS NULL THEN r.trace_id ELSE COALESCE(tx.trace_id, ev.trace_id) END,
    m.provider || '/' || m.model,
    m.create_time,
    m.create_time,
    NULL::timestamptz,
    m.latency_ms,
    m.run_id,
    m.task_id,
    NULL::text,
    NULL::uuid
  FROM runtime.model_invocation_audit m
  LEFT JOIN runtime.run_record r ON r.id = m.run_id
  LEFT JOIN task.task_execution tx ON tx.id = m.task_id AND tx.tenant_id = m.tenant_id
  LEFT JOIN LATERAL (
      SELECT e.trace_id
        FROM task.task_event e
       WHERE e.entity_type = 'EXECUTION'
         AND e.entity_id = m.task_id AND e.tenant_id = m.tenant_id
         AND NOT e.is_deleted AND NULLIF(e.trace_id, '') IS NOT NULL AND tx.trace_id IS NULL
       ORDER BY e.seq
       LIMIT 1
  ) ev ON true
  LEFT JOIN control.platform_user pu ON pu.id = COALESCE(r.user_id, tx.actor_user_id)
  LEFT JOIN control.agent_definition ad ON ad.id = COALESCE(r.agent_id, tx.agent_id)
 WHERE m.tenant_id = :tenant_id
   AND m.is_deleted = false
"""

# 操作行：一次 Run = 一次业务操作。列位置与 `_EVENT_PROJECTION_SQL` 一致，`summary`
# 取本轮输入摘要（只给列表展示，详情/导出不选这一列）。
_RUN_PROJECTION_SQL = """
SELECT
    r.id AS audit_id,
    'RUN' AS audit_type,
    'RUN' AS resource_type,
    r.id::text AS resource_id,
    r.user_id AS actor_user_id,
    pu.display_name AS actor_name,
    r.agent_id AS agent_id,
    ad.name AS agent_name,
    COALESCE(r.channel_json->>'type', 'WEBCHAT') AS action,
    CASE r.status::text
        WHEN 'COMPLETED' THEN 'SUCCESS'
        WHEN 'FAILED' THEN 'FAILED'
        WHEN 'CANCELLED' THEN 'CANCELLED'
        ELSE 'RUNNING'
    END AS result_status,
    r.trace_id AS trace_id,
    'RUN/' || r.id::text AS target,
    COALESCE(r.start_time, r.create_time) AS occurred_at,
    r.start_time AS started_at,
    r.end_time AS finished_at,
    CASE
        WHEN r.start_time IS NOT NULL AND r.end_time IS NOT NULL
            THEN (EXTRACT(EPOCH FROM (r.end_time - r.start_time)) * 1000)::bigint
        ELSE NULL::bigint
    END AS latency_ms,
    r.id AS run_id,
    NULL::uuid AS task_id,
    left(r.input_text, 120) AS summary,
    NULL::uuid AS business_trace_id
  FROM runtime.run_record r
  LEFT JOIN control.platform_user pu ON pu.id = r.user_id
  LEFT JOIN control.agent_definition ad ON ad.id = r.agent_id
 WHERE r.tenant_id = :tenant_id
   AND r.is_deleted = false
"""


def _task_trace_join(*, page: bool) -> str:
    if page:
        tenant, task = ":tenant_id", "p.task_id"
        missing = "p.audit_type = 'RUN' AND p.task_id IS NOT NULL AND p.trace_id IS NULL"
    else:
        tenant, task, missing = "tx.tenant_id", "tx.id", "tx.trace_id IS NULL"
    return f"""  LEFT JOIN LATERAL (
      SELECT e.trace_id FROM task.task_event e
       WHERE e.tenant_id = {tenant} AND e.entity_type = 'EXECUTION'
         AND e.entity_id = {task} AND e.is_deleted = false
         AND NULLIF(e.trace_id, '') IS NOT NULL AND {missing}
       ORDER BY e.seq LIMIT 1
  ) ev ON true
"""


def _task_projection(*, defer_trace: bool) -> str:
    # 冻结技能仍在分页前读取，避免掩盖页外的非法快照。
    trace = "tx.trace_id" if defer_trace else "COALESCE(tx.trace_id, ev.trace_id)"
    history = "" if defer_trace else _task_trace_join(page=False)
    return f"""
SELECT
    tx.id AS audit_id, 'RUN' AS audit_type, 'TASK' AS resource_type,
    tx.id::text AS resource_id, tx.actor_user_id AS actor_user_id,
    pu.display_name AS actor_name, tx.agent_id AS agent_id, ad.name AS agent_name,
    'BACKGROUND_TASK' AS action,
    CASE tx.status WHEN 'COMPLETED' THEN 'SUCCESS' ELSE tx.status END AS result_status,
    {trace} AS trace_id, 'TASK/' || tx.id::text AS target,
    COALESCE(tx.started_at, tx.create_time) AS occurred_at,
    tx.started_at AS started_at, tx.finished_at AS finished_at,
    CASE WHEN tx.started_at IS NOT NULL AND tx.finished_at IS NOT NULL
         THEN (EXTRACT(EPOCH FROM (tx.finished_at - tx.started_at)) * 1000)::bigint
         ELSE NULL::bigint END AS latency_ms,
    NULL::uuid AS run_id, tx.id AS task_id,
    left(COALESCE(NULLIF(tx.input_json->>'prompt', ''),
                  NULLIF(tx.input_json->>'text', ''), frozen.skill_key), 120) AS summary,
    NULL::uuid AS business_trace_id
  FROM task.task_execution tx
  LEFT JOIN control.platform_user pu ON pu.id = tx.actor_user_id AND pu.tenant_id = tx.tenant_id
  LEFT JOIN control.agent_definition ad ON ad.id = tx.agent_id AND ad.tenant_id = tx.tenant_id
{history}  LEFT JOIN LATERAL (
      SELECT skill->>'key' AS skill_key
        FROM jsonb_array_elements(tx.execution_snapshot_json->'skills') skill
       WHERE skill->>'skill_id' = tx.skill_id::text LIMIT 1
  ) frozen ON true
 WHERE tx.tenant_id = :tenant_id AND tx.is_deleted = false
"""


def _projection(*, defer_trace: bool) -> str:
    return "\n\nUNION ALL\n".join((
        _EVENT_PROJECTION_SQL, _RUN_PROJECTION_SQL, _task_projection(defer_trace=defer_trace),
    ))


# 详情按 `audit_type` 定位来源表：4 张表的 UUID 不互通，来源表必须显式指定，不猜表。
# 每类只取该来源表独有字段 + 原始 run_id/task_id（关联可读性判定用，config 无关联）。
_DETAIL_EXTRAS_SQL = {
    "CONFIG": """
        SELECT NULL::uuid AS run_id, NULL::uuid AS task_id,
               before_json, after_json, source_ip
          FROM control.config_audit_log
         WHERE id = :audit_id
           AND tenant_id = :tenant_id
           AND is_deleted = false
    """,
    "TOOL": """
        SELECT run_id, task_id, tool_call_id, tool_kind, prepared_args_hash,
               args_preview_json, error_code,
               adjudication_decision, adjudicator_ref, final_command_hash,
               diagnostic_json
          FROM runtime.tool_call_audit
         WHERE id = :audit_id
           AND tenant_id = :tenant_id
           AND is_deleted = false
    """,
    "EGRESS": """
        SELECT run_id, task_id, target_type, adapter_key, platform_id, method,
               policy_decision, status_code, error_code
          FROM runtime.egress_audit
         WHERE id = :audit_id
           AND tenant_id = :tenant_id
           AND is_deleted = false
    """,
    "MODEL": """
        SELECT run_id, task_id, provider, model, attempt, retry_reason,
               input_tokens, output_tokens, error_code
          FROM runtime.model_invocation_audit
         WHERE id = :audit_id
           AND tenant_id = :tenant_id
           AND is_deleted = false
    """,
}

# 关联可读性：目标行存在且同租户且未软删。表名取自本字面量，不入参。
_RELATION_SQL = {
    "run_id": """
        SELECT id FROM runtime.run_record
         WHERE id = :relation_id
           AND tenant_id = :tenant_id
           AND is_deleted = false
    """,
    "task_id": """
        SELECT id FROM task.task_execution
         WHERE id = :relation_id
           AND tenant_id = :tenant_id
           AND is_deleted = false
    """,
}

RELATION_KEYS = ("run_id", "task_id")


@dataclass(frozen=True)
class AuditDetailRecord:
    """详情查询结果：统一投影行 + 来源表独有字段 + 可读的关联与 missing 标记。"""

    audit_type: str
    row: dict[str, Any]
    extras: dict[str, Any]
    related: dict[str, str]
    related_missing: bool


@dataclass(frozen=True)
class AuditQueryFilters:
    """API-01 的筛选条件；未设置即不过滤。`keyword` 跨用户、Agent、目标、动作和追踪信息模糊匹配。"""

    audit_type: str | None = None
    resource_type: str | None = None
    resource_id: uuid.UUID | None = None
    actor_user_id: uuid.UUID | None = None
    agent_id: uuid.UUID | None = None
    action: str | None = None
    result_status: str | None = None
    trace_id: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    keyword: str | None = None
    run_id: uuid.UUID | None = None
    task_id: uuid.UUID | None = None


def _text(value: uuid.UUID | None) -> str | None:
    return None if value is None else str(value)


def _where(filters: AuditQueryFilters, *, view: str = "detail") -> tuple[str, dict[str, Any]]:
    """按投影列拼装 WHERE；列名与操作符全部来自本函数字面量，值一律走绑定参数。

    `agent_id` 也按投影列过滤：运行类行由 `run_record` / `task_execution` 补齐该列，
    config 类行投影为 `NULL`，而 `NULL = :agent_id` 不成立 —— 因此该条件只命中运行类行。
    操作视图在外层再收窄到 `RUN / CONFIG / EGRESS`，事件行不参与默认列表。
    """
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if view == "operation":
        clauses.append("audit_type IN ('RUN', 'CONFIG', 'EGRESS')")
    else:
        # 明细视图只含事件行：RUN 操作行只存在于操作视图
        clauses.append("audit_type <> 'RUN'")
    exact = {
        "audit_type": filters.audit_type,
        "resource_type": filters.resource_type,
        "resource_id": _text(filters.resource_id),
        "actor_user_id": _text(filters.actor_user_id),
        "agent_id": _text(filters.agent_id),
        "action": filters.action,
        "result_status": filters.result_status,
        "trace_id": filters.trace_id,
        "run_id": filters.run_id,
        "task_id": filters.task_id,
    }
    for column, value in exact.items():
        if value is not None:
            clauses.append(f"{column} = :{column}")
            params[column] = value
    if filters.audit_type == "EGRESS" and filters.run_id is not None and filters.task_id is None:
        clauses.append("task_id IS NULL")
    if filters.start_time is not None:
        clauses.append("occurred_at >= :start_time")
        params["start_time"] = filters.start_time
    if filters.end_time is not None:
        clauses.append("occurred_at <= :end_time")
        params["end_time"] = filters.end_time
    if filters.keyword:
        clauses.append(
            "(action ILIKE :keyword OR resource_type ILIKE :keyword"
            " OR trace_id ILIKE :keyword OR actor_name ILIKE :keyword"
            " OR actor_user_id::text ILIKE :keyword OR agent_name ILIKE :keyword"
            " OR agent_id::text ILIKE :keyword OR resource_id::text ILIKE :keyword"
            " OR target ILIKE :keyword OR summary ILIKE :keyword)"
        )
        params["keyword"] = f"%{filters.keyword}%"
    if not clauses:
        return "", params
    return " WHERE " + " AND ".join(clauses), params


def _defer_task_trace(view: str, params: dict[str, Any]) -> bool:
    # 空关键词没有绑定参数，空追踪号仍是精确筛选。
    return (
        view == "operation" and params.get("audit_type") in (None, "RUN")
        and "keyword" not in params and "trace_id" not in params
    )


def _list_source(view: str, where: str, *, audit_type: str | None, defer_trace: bool) -> str:
    if view == "operation" and audit_type in (None, "RUN"):
        return _operation_source(where, run_only=audit_type == "RUN", defer_trace=defer_trace)
    filtered = f"SELECT * FROM ({_projection(defer_trace=False)}) u{where}"
    if view != "operation":
        return (
            "SELECT filtered.*, NULL::bigint AS egress_count, NULL::text AS egress_status, "
            "NULL::bigint AS egress_blocked_count "
            f"FROM ({filtered}) filtered"
        )
    return _group_egress(filtered)


def _group_egress(filtered: str) -> str:
    # Separate Task and Run namespaces. Unassociated records remain individual rows.
    return f"""
        SELECT * FROM (
            SELECT filtered.*, row_number() OVER (egress_order) AS row_rank,
                   CASE WHEN grouped THEN count(*) OVER (egress_group) END AS egress_count,
                   CASE WHEN grouped THEN count(*) FILTER (WHERE result_status IN ('BLOCKED', 'DENIED'))
                       OVER (egress_group) END AS egress_blocked_count,
                   CASE WHEN grouped THEN
                       CASE
                           WHEN bool_or(result_status = 'BLOCKED') OVER (egress_group)
                               THEN 'BLOCKED'
                           WHEN bool_or(result_status = 'DENIED') OVER (egress_group) THEN 'DENIED'
                           WHEN bool_or(result_status = 'FAILED') OVER (egress_group) THEN 'FAILED'
                       END
                   END AS egress_status
              FROM (
                  SELECT matched.*,
                         (audit_type = 'EGRESS' AND coalesce(task_id, run_id) IS NOT NULL) AS grouped
                    FROM ({filtered}) matched
              ) filtered
            WINDOW egress_group AS (
                PARTITION BY audit_type, grouped, CASE WHEN grouped THEN task_id END,
                             CASE WHEN grouped AND task_id IS NULL THEN run_id END,
                             CASE WHEN NOT grouped THEN audit_id END
            ), egress_order AS (egress_group ORDER BY occurred_at DESC, audit_id DESC)
        ) ranked WHERE row_rank = 1
    """


def _operation_source(where: str, *, run_only: bool, defer_trace: bool) -> str:
    columns = ", ".join(LIST_COLUMNS)
    run_egress = (
        "runtime.egress_audit WHERE tenant_id = :tenant_id AND is_deleted = false"
        if run_only else "matched_egress WHERE true"
    )
    visible_groups = _group_egress("SELECT * FROM visible_egress")
    return f"""
        WITH matched_runs AS (
            SELECT * FROM ({_RUN_PROJECTION_SQL}) r{where}
        ), matched_tasks AS (
            SELECT * FROM ({_task_projection(defer_trace=defer_trace)}) t{where}
        ), matched_egress AS (
            SELECT * FROM ({_EVENT_PROJECTION_SQL}) e{where} AND audit_type = 'EGRESS'
        ), run_counts AS (
            SELECT run_id, count(*) AS egress_count,
                   count(*) FILTER (WHERE result_status IN ('BLOCKED', 'DENIED')) AS egress_blocked_count
              FROM {run_egress}
               AND task_id IS NULL AND run_id IN (SELECT run_id FROM matched_runs)
             GROUP BY run_id
        ), task_counts AS (
            SELECT task_id, count(*) AS egress_count,
                   count(*) FILTER (WHERE result_status IN ('BLOCKED', 'DENIED')) AS egress_blocked_count
              FROM runtime.egress_audit
             WHERE tenant_id = :tenant_id AND is_deleted = false
               AND task_id IN (SELECT task_id FROM matched_tasks)
             GROUP BY task_id
        ), visible_egress AS (
            SELECT e.* FROM matched_egress e
             WHERE NOT EXISTS (
                 SELECT 1 FROM matched_runs r
                  WHERE r.run_id = CASE WHEN e.task_id IS NULL THEN e.run_id END
             )
               AND NOT EXISTS (SELECT 1 FROM matched_tasks t WHERE t.task_id = e.task_id)
        )
        SELECT {columns}, NULL::bigint AS egress_count, NULL::text AS egress_status,
               NULL::bigint AS egress_blocked_count
          FROM ({_EVENT_PROJECTION_SQL}) c{where} AND audit_type = 'CONFIG'
        UNION ALL
        SELECT {columns}, egress_count, NULL::text, egress_blocked_count
          FROM matched_runs LEFT JOIN run_counts USING (run_id)
        UNION ALL
        SELECT {columns}, egress_count, NULL::text, egress_blocked_count
          FROM matched_tasks LEFT JOIN task_counts USING (task_id)
        UNION ALL
        SELECT {columns}, egress_count, egress_status, egress_blocked_count
          FROM ({visible_groups}) g
    """


def _page_sql(source: str, *, defer_trace: bool) -> str:
    columns = (*LIST_COLUMNS, "egress_count", "egress_status", "egress_blocked_count")
    page = (
        f"SELECT {', '.join(columns)} FROM ({source}) listed "
        "ORDER BY occurred_at DESC, audit_id DESC OFFSET :offset LIMIT :limit"
    )
    if not defer_trace:
        return page
    projected = ", ".join(
        "COALESCE(p.trace_id, ev.trace_id) AS trace_id" if column == "trace_id" else f"p.{column}"
        for column in columns
    )
    return (
        f"SELECT {projected} FROM ({page}) p {_task_trace_join(page=True)}"
        "ORDER BY p.occurred_at DESC, p.audit_id DESC"
    )


class AuditQueryRepository:
    """只读聚合读取；count 与分页各一次往返，行数不产生额外查询。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def filter_options(
        self, tenant_id: str, filters: AuditQueryFilters, *, view: str
    ) -> tuple[list[str], list[str]]:
        scope = replace(filters, resource_type=None, result_status=None)
        where, params = _where(scope, view=view)
        projection = _projection(defer_trace=_defer_task_trace(view, params))
        row = (await self._session.execute(
            text(f"""
                SELECT array_agg(DISTINCT resource_type ORDER BY resource_type) FILTER
                           (WHERE resource_type IS NOT NULL
                              AND (:active_result IS NULL OR result_status = :active_result)) AS resources,
                       array_agg(DISTINCT result_status ORDER BY result_status) FILTER
                           (WHERE result_status IS NOT NULL
                              AND (:active_resource IS NULL OR resource_type = :active_resource)) AS results
                  FROM ({projection}) u{where}
            """).bindparams(
                bindparam("active_result", type_=String()),
                bindparam("active_resource", type_=String()),
            ),
            {"tenant_id": tenant_id, **params, "active_result": filters.result_status,
             "active_resource": filters.resource_type},
        )).one()
        return row.resources or [], row.results or []

    async def count(
        self, tenant_id: str, filters: AuditQueryFilters, *, view: str = "detail"
    ) -> int:
        where, params = _where(filters, view=view)
        defer_trace = _defer_task_trace(view, params)
        source = _list_source(view, where, audit_type=filters.audit_type, defer_trace=defer_trace)
        total = await self._session.scalar(
            text(f"SELECT count(*) FROM ({source}) listed"),
            {"tenant_id": tenant_id, **params},
        )
        return int(total or 0)

    async def page(
        self,
        tenant_id: str,
        filters: AuditQueryFilters,
        page: int,
        page_size: int,
        *,
        view: str = "detail",
    ) -> list[dict[str, Any]]:
        where, params = _where(filters, view=view)
        defer_trace = _defer_task_trace(view, params)
        source = _list_source(view, where, audit_type=filters.audit_type, defer_trace=defer_trace)
        rows = await self._session.execute(
            text(_page_sql(source, defer_trace=defer_trace)),
            {
                "tenant_id": tenant_id,
                **params,
                "offset": (page - 1) * page_size,
                "limit": page_size,
            },
        )
        return [dict(row) for row in rows.mappings()]

    async def all_rows(
        self, tenant_id: str, filters: AuditQueryFilters
    ) -> list[dict[str, Any]]:
        """API-06 导出执行：固定四表事件投影（导出永远是全量明细，不受列表视图影响）。"""
        where, params = _where(filters)
        columns = ", ".join(PROJECTED_COLUMNS)
        rows = await self._session.execute(
            text(
                f"SELECT {columns} FROM ({_EVENT_PROJECTION_SQL}) u{where} "
                "ORDER BY occurred_at DESC, audit_id DESC"
            ),
            {"tenant_id": tenant_id, **params},
        )
        return [dict(row) for row in rows.mappings()]

    async def detail(
        self, tenant_id: str, audit_id: uuid.UUID, audit_type: str
    ) -> AuditDetailRecord | None:
        """按 `(tenant_id, audit_id, audit_type)` 单表命中；不存在/已归档返回 None。"""
        row = await self._projected_row(tenant_id, audit_id, audit_type)
        if row is None:
            return None
        extras = await self._extras(tenant_id, audit_id, audit_type)
        related, related_missing = await self._relation_state(tenant_id, extras)
        return AuditDetailRecord(
            audit_type=audit_type,
            row=row,
            extras=extras,
            related=related,
            related_missing=related_missing,
        )

    async def _projected_row(
        self, tenant_id: str, audit_id: uuid.UUID, audit_type: str
    ) -> dict[str, Any] | None:
        """复用 API-01 的事件投影取单行，保证详情与明细列表字段口径一致。"""
        columns = ", ".join(f"u.{column}" for column in PROJECTED_COLUMNS)
        rows = await self._session.execute(
            text(
                f"SELECT {columns} FROM ({_EVENT_PROJECTION_SQL}) u "
                "WHERE u.audit_id = :audit_id AND u.audit_type = :audit_type"
            ),
            {"tenant_id": tenant_id, "audit_id": audit_id, "audit_type": audit_type},
        )
        row = rows.mappings().first()
        return None if row is None else dict(row)

    async def _extras(
        self, tenant_id: str, audit_id: uuid.UUID, audit_type: str
    ) -> dict[str, Any]:
        rows = await self._session.execute(
            text(_DETAIL_EXTRAS_SQL[audit_type]),
            {"tenant_id": tenant_id, "audit_id": audit_id},
        )
        row = rows.mappings().first()
        return {} if row is None else dict(row)

    async def _relation_state(
        self, tenant_id: str, extras: dict[str, Any]
    ) -> tuple[dict[str, str], bool]:
        """E-01：关联只在真实可读时进入 `related`；不可读即置空并标记 missing。"""
        related: dict[str, str] = {}
        related_missing = False
        for key in RELATION_KEYS:
            relation_id = extras.get(key)
            if relation_id is None:
                continue
            if await self._relation_readable(tenant_id, key, relation_id):
                related[key] = str(relation_id)
            else:
                related_missing = True
        return related, related_missing

    async def _relation_readable(
        self, tenant_id: str, key: str, relation_id: uuid.UUID
    ) -> bool:
        found = await self._session.scalar(
            text(_RELATION_SQL[key]),
            {"tenant_id": tenant_id, "relation_id": relation_id},
        )
        return found is not None
