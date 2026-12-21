"""Read only final messages for a tenant-scoped set of executions."""

from muad_message_delivery.summary import business_status, delivery_summary, target_status

__all__ = [
    "CURRENT_TASK_OUTPUT",
    "FINAL_MESSAGES_SQL",
    "business_status",
    "delivery_summary",
    "target_status",
    "target_facts_sql",
]

#: 用于 JOIN runtime.artifact a 与 task.task_execution e 的用户可见产物查询。
CURRENT_TASK_OUTPUT = (
    "a.tenant_id = e.tenant_id AND a.is_deleted = false AND a.artifact_type = 'OUTPUT' "
    "AND a.size > 0 AND a.metadata_json ->> 'attempt' = CAST(e.attempt AS text)"
)


def target_facts_sql(
    *,
    tenant_expr: str,
    execution_expr: str,
    final_key_expr: str | None = None,
) -> str:
    """一个目标一条事实：outbox/runtime 按 (message_key, target_key) 合并，legacy 仅取未接管行。"""
    outbox_filter = (
        f" AND message_key = {final_key_expr} AND kind = 'TASK_RESULT'"
        if final_key_expr is not None
        else ""
    )
    legacy_filter = (
        f" AND d.delivery_kind = 'PUSH' AND d.delivery_key = {final_key_expr}"
        if final_key_expr is not None
        else ""
    )
    return f"""
    SELECT COALESCE(m.message_key, o.message_key) AS message_key,
           COALESCE(m.target_key, o.target_key) AS target_key,
           COALESCE(m.route_json->>'channel', o.route_json->>'channel') AS channel,
           COALESCE(m.status, o.status) AS status,
           m.delivered_at AS delivered_at,
           m.id AS delivery_id
    FROM (
        SELECT message_key, target_key, route_json, status
        FROM task.message_outbox
        WHERE tenant_id = {tenant_expr} AND task_id = {execution_expr}
          AND NOT is_deleted{outbox_filter}
    ) o
    FULL JOIN (
        SELECT id, message_key, target_key, route_json, status, delivered_at
        FROM runtime.message_delivery
        WHERE tenant_id = {tenant_expr} AND owner_type = 'TASK'
          AND owner_id = {execution_expr} AND NOT is_deleted{outbox_filter}
    ) m USING (message_key, target_key)
    UNION ALL
    SELECT d.delivery_key, d.id::text, r.channel, d.status,
           NULL::timestamptz, NULL::uuid
    FROM task.task_delivery d
    LEFT JOIN task.delivery_route r
      ON r.id = d.delivery_route_id AND r.tenant_id = d.tenant_id AND NOT r.is_deleted
    WHERE d.tenant_id = {tenant_expr} AND d.execution_id = {execution_expr}
      AND NOT d.is_deleted AND d.superseded_at IS NULL{legacy_filter}
    """


FINAL_MESSAGES_SQL = f"""
WITH executions AS (
    SELECT t.id, t.tenant_id, t.finished_at, t.result_json->>'result_status' AS result_status,
           COALESCE(r.delivery_intent,
               CASE WHEN t.immediate_route_id IS NOT NULL THEN 'PUSH' ELSE 'NONE' END
           ) AS delivery_intent,
           'execution:' || t.id::text || ':' || 'final' AS final_key
    FROM task.task_execution t
    LEFT JOIN task.task_schedule_revision r ON r.id=t.schedule_revision_id
        AND r.tenant_id=t.tenant_id AND NOT r.is_deleted
    WHERE t.tenant_id=:tenant_id AND t.id = ANY(CAST(:execution_ids AS uuid[])) AND NOT t.is_deleted
)
SELECT root.id, root.finished_at, root.delivery_intent, root.result_status, outputs.artifact_count,
       facts.channel, facts.status, facts.delivered_at, facts.message_key, facts.target_key,
       (SELECT a.result_json->'parts' FROM runtime.message_delivery_attempt a
        WHERE a.tenant_id=root.tenant_id AND a.delivery_id=facts.delivery_id
        ORDER BY a.attempt_no DESC LIMIT 1) AS parts_json
FROM executions root
CROSS JOIN LATERAL (
    SELECT count(DISTINCT a.logical_file_id) AS artifact_count
    FROM task.task_execution e JOIN runtime.artifact a ON a.task_id=e.id
    WHERE e.tenant_id=root.tenant_id AND NOT e.is_deleted
      AND (e.id=root.id OR e.parent_id=root.id) AND {CURRENT_TASK_OUTPUT}
) outputs
LEFT JOIN LATERAL (
    {target_facts_sql(
        tenant_expr="root.tenant_id", execution_expr="root.id", final_key_expr="root.final_key"
    )}
) facts ON TRUE
ORDER BY root.id, facts.target_key
"""
