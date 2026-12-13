"""Read only final messages for a tenant-scoped set of executions."""

#: 用于 JOIN runtime.artifact a 与 task.task_execution e 的用户可见产物查询。
CURRENT_TASK_OUTPUT = (
    "a.tenant_id = e.tenant_id AND a.is_deleted = false AND a.artifact_type = 'OUTPUT' "
    "AND a.size > 0 AND a.metadata_json ->> 'attempt' = CAST(e.attempt AS text)"
)

FINAL_MESSAGES_SQL = f"""
WITH executions AS (
    SELECT t.id, t.tenant_id, t.finished_at, t.result_json->>'result_status' AS result_status,
           r.delivery_intent, 'execution:' || t.id::text || ':' || 'final' AS final_key
    FROM task.task_execution t
    LEFT JOIN task.task_schedule_revision r ON r.id=t.schedule_revision_id
        AND r.tenant_id=t.tenant_id AND NOT r.is_deleted
    WHERE t.tenant_id=:tenant_id AND t.id = ANY(CAST(:execution_ids AS uuid[])) AND NOT t.is_deleted
)
SELECT root.id, root.finished_at, root.delivery_intent, root.result_status, outputs.artifact_count, facts.*
FROM executions root
CROSS JOIN LATERAL (
    SELECT count(DISTINCT a.logical_file_id) AS artifact_count
    FROM task.task_execution e JOIN runtime.artifact a ON a.task_id=e.id
    WHERE e.tenant_id=root.tenant_id AND NOT e.is_deleted
      AND (e.id=root.id OR e.parent_id=root.id) AND {CURRENT_TASK_OUTPUT}
) outputs
LEFT JOIN LATERAL (
    SELECT COALESCE(m.route_json->>'channel', o.route_json->>'channel') AS channel,
           COALESCE(m.status, o.status) AS status, m.delivered_at
    FROM (
        SELECT target_key, route_json, status FROM task.message_outbox
        WHERE tenant_id=root.tenant_id AND task_id=root.id AND message_key=root.final_key
            AND kind='TASK_RESULT' AND NOT is_deleted
    ) o FULL JOIN (
        SELECT target_key, route_json, status, delivered_at FROM runtime.message_delivery
        WHERE tenant_id=root.tenant_id AND owner_type='TASK' AND owner_id=root.id
            AND message_key=root.final_key AND kind='TASK_RESULT' AND NOT is_deleted
    ) m USING (target_key)
    UNION ALL
    SELECT r.channel, d.status, NULL
    FROM task.task_delivery d
    LEFT JOIN task.delivery_route r ON r.id=d.delivery_route_id
        AND r.tenant_id=d.tenant_id AND NOT r.is_deleted
    WHERE d.tenant_id=root.tenant_id AND d.execution_id=root.id AND NOT d.is_deleted
        AND d.delivery_kind='PUSH' AND d.delivery_key=root.final_key
        AND (d.status <> 'CANCELLED' OR NOT EXISTS (
            SELECT 1 FROM task.message_outbox o WHERE o.tenant_id=root.tenant_id
                AND o.task_id=root.id AND o.message_key=root.final_key AND NOT o.is_deleted
        ))
) facts ON TRUE
ORDER BY root.id, facts.channel, facts.status
"""
