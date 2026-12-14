# ruff: noqa: E501
"""One read-only SQL snapshot: aggregate before joining to avoid multiplying facts."""

_EGRESS_REQUESTS = """
egress_requests AS MATERIALIZED (
  SELECT CASE WHEN method IS NOT NULL AND left(operation, length(method) + 2) = method || ' /'
    THEN target || substring(operation FROM length(method) + 2) ELSE target END AS url,
    method, platform_id, result_status, policy_decision, latency_ms
  FROM runtime.egress_audit
  WHERE tenant_id = :tenant_id AND NOT is_deleted
    AND target_type = 'HTTP' AND phase = 'completed'
    AND create_time >= :start AND create_time <= :now
)
"""

_EGRESS_GROUPS = """
egress_groups AS (
  SELECT url, method, platform_id, count(*) AS request_count,
    count(*) FILTER (WHERE policy_decision IN ('DENY','BLOCKED') OR result_status = 'BLOCKED') AS blocked_count
  FROM egress_requests GROUP BY url, method, platform_id
)
"""

_EGRESS_ORDER = "request_count DESC, url, method, platform_id"

_EGRESS_PLATFORMS = """
egress_platforms AS (
  SELECT e.*, matched.platform_name FROM egress_page e
  LEFT JOIN LATERAL (
    SELECT CASE WHEN count(*) = 1 THEN min(name) END AS platform_name FROM (
      SELECT p.name, dense_rank() OVER (ORDER BY
        (p.id = e.platform_id) DESC NULLS LAST,
        length(rtrim(p.resolver_config_json->>'base_url', '/')) DESC NULLS LAST) AS priority
      FROM control.project_platform p
      WHERE p.tenant_id = :tenant_id AND NOT p.is_deleted AND (
        p.id = e.platform_id OR (e.platform_id IS NULL AND (
          e.url = rtrim(p.resolver_config_json->>'base_url', '/') OR
          left(e.url, length(rtrim(p.resolver_config_json->>'base_url', '/')) + 1) =
            rtrim(p.resolver_config_json->>'base_url', '/') || '/')))
    ) candidates WHERE priority = 1
  ) matched ON true
)
"""

_EGRESS_SUMMARY = """
jsonb_build_object(
    'request_count', (SELECT count(*) FROM egress_requests),
    'sent_count', (SELECT count(*) FROM egress_requests WHERE policy_decision IN ('ALLOW','ALLOWED')),
    'completed_count', (SELECT count(*) FROM egress_requests WHERE result_status IN ('OK','COMPLETED','SUCCESS')),
    'failed_count', (SELECT count(*) FROM egress_requests WHERE result_status IN ('FAILED','ERROR','TIMEOUT')),
    'blocked_count', (SELECT count(*) FROM egress_requests WHERE policy_decision IN ('DENY','BLOCKED') OR result_status = 'BLOCKED'),
    'average_latency_ms', (SELECT avg(latency_ms) FROM egress_requests WHERE latency_ms IS NOT NULL)
)
"""

_EGRESS_ROWS = f"""
coalesce((SELECT jsonb_agg(jsonb_build_object(
      'url', url, 'method', method, 'platform_name', platform_name,
      'request_count', request_count, 'blocked_count', blocked_count
    ) ORDER BY {_EGRESS_ORDER}) FROM egress_platforms), '[]'::jsonb)
"""

EGRESS_TARGETS_SQL = f"""
WITH {_EGRESS_REQUESTS}, {_EGRESS_GROUPS}, totals AS (
  SELECT count(*) AS total FROM egress_groups
), egress_page AS (
  SELECT * FROM egress_groups
  ORDER BY {_EGRESS_ORDER} LIMIT :page_size OFFSET :offset
), {_EGRESS_PLATFORMS}
SELECT jsonb_build_object(
  'summary', {_EGRESS_SUMMARY},
  'items', {_EGRESS_ROWS},
  'total', total
)
FROM totals
"""

OVERVIEW_SQL = f"""
WITH all_runs AS MATERIALIZED (
  SELECT id, tenant_id, agent_id, user_id, status, create_time, start_time, end_time
  FROM runtime.run_record
  WHERE tenant_id = :tenant_id AND NOT is_deleted AND create_time <= :now
), period_runs AS (
  SELECT * FROM all_runs WHERE create_time >= :start
), all_tasks AS MATERIALIZED (
  SELECT id, tenant_id, status, create_time, finished_at, deadline_at
  FROM task.task_execution
  WHERE tenant_id = :tenant_id AND NOT is_deleted
    AND parent_id IS NULL AND create_time <= :now
), period_tasks AS (
  SELECT * FROM all_tasks WHERE create_time >= :start
), period_failed_deliveries AS MATERIALIZED (
  SELECT count(*) AS total FROM (
    SELECT DISTINCT t.id, facts.message_key, facts.target_key
    FROM period_tasks t
    JOIN LATERAL (
      SELECT o.message_key, o.target_key, COALESCE(m.status, o.status) AS status
      FROM task.message_outbox o
      LEFT JOIN runtime.message_delivery m
        ON m.tenant_id = o.tenant_id AND m.message_key = o.message_key
       AND m.target_key = o.target_key AND NOT m.is_deleted
      WHERE o.tenant_id = t.tenant_id AND o.task_id = t.id AND NOT o.is_deleted
      UNION ALL
      SELECT m.message_key, m.target_key, m.status
      FROM runtime.message_delivery m
      WHERE m.tenant_id = t.tenant_id AND m.owner_type = 'TASK'
        AND m.owner_id = t.id AND NOT m.is_deleted
        AND NOT EXISTS (
          SELECT 1 FROM task.message_outbox o2
          WHERE o2.tenant_id = m.tenant_id AND o2.task_id = m.owner_id
            AND o2.message_key = m.message_key AND o2.target_key = m.target_key
            AND NOT o2.is_deleted)
      UNION ALL
      SELECT d.delivery_key, d.id::text, d.status
      FROM task.task_delivery d
      WHERE d.tenant_id = t.tenant_id AND d.execution_id = t.id
        AND NOT d.is_deleted
        AND NOT EXISTS (
          SELECT 1 FROM task.message_outbox o3
          WHERE o3.tenant_id = d.tenant_id AND o3.task_id = d.execution_id
            AND o3.message_key = d.delivery_key AND NOT o3.is_deleted)
    ) facts ON TRUE
    WHERE CASE
      WHEN facts.status = 'SENT' THEN 'DELIVERED'
      WHEN facts.status IN ('PREPARING', 'DELIVERING', 'PENDING') THEN 'PENDING'
      WHEN facts.status = 'APPLIED' THEN 'UNKNOWN'
      ELSE facts.status END = 'FAILED'
  ) failed
), model_requests AS MATERIALIZED (
  SELECT a.create_time, a.input_tokens, a.output_tokens
  FROM runtime.model_invocation_audit a
  JOIN all_runs r ON r.id = a.run_id AND r.tenant_id = a.tenant_id
  WHERE a.tenant_id = :tenant_id AND NOT a.is_deleted
    AND a.create_time >= :start AND a.create_time <= :now
), calendar AS (
  SELECT day::date AS day FROM generate_series(
    (CAST(:start AS timestamptz) AT TIME ZONE :tz)::date,
    (CAST(:now AS timestamptz) AT TIME ZONE :tz)::date,
    interval '1 day'
  ) AS day
), {_EGRESS_REQUESTS}, {_EGRESS_GROUPS}, egress_page AS (
  SELECT * FROM egress_groups ORDER BY {_EGRESS_ORDER} LIMIT 10
), {_EGRESS_PLATFORMS}, run_stats AS (
  SELECT count(*) AS total, count(DISTINCT user_id) AS active_users,
    count(*) FILTER (WHERE status = 'FAILED') AS failed,
    100.0 * count(*) FILTER (WHERE status = 'COMPLETED') /
      nullif(count(*) FILTER (WHERE status IN ('COMPLETED','FAILED')), 0) AS success_rate,
    avg(extract(epoch FROM (end_time - start_time)) * 1000) FILTER (
      WHERE status IN ('COMPLETED','FAILED','CANCELLED')
        AND start_time IS NOT NULL AND end_time >= start_time AND end_time <= :now
    ) AS average_duration
  FROM period_runs
), model_stats AS (
  SELECT count(*) AS total, sum(input_tokens) AS inputs, sum(output_tokens) AS outputs,
    count(*) FILTER (WHERE input_tokens IS NOT NULL AND output_tokens IS NOT NULL) AS reported
  FROM model_requests
), run_created AS (
  SELECT (create_time AT TIME ZONE :tz)::date AS day, count(*) AS total
  FROM period_runs GROUP BY day
), run_failed AS (
  SELECT (end_time AT TIME ZONE :tz)::date AS day, count(*) AS total
  FROM all_runs WHERE status = 'FAILED' AND end_time >= :start AND end_time <= :now
  GROUP BY day
), task_created AS (
  SELECT (create_time AT TIME ZONE :tz)::date AS day, count(*) AS total
  FROM period_tasks GROUP BY day
), task_failed AS (
  SELECT (finished_at AT TIME ZONE :tz)::date AS day, count(*) AS total
  FROM all_tasks WHERE status = 'FAILED' AND finished_at >= :start AND finished_at <= :now
  GROUP BY day
), token_days AS (
  SELECT (create_time AT TIME ZONE :tz)::date AS day, count(*) AS total,
    sum(input_tokens) AS inputs, sum(output_tokens) AS outputs,
    count(*) FILTER (WHERE input_tokens IS NOT NULL AND output_tokens IS NOT NULL) AS reported
  FROM model_requests GROUP BY day
), rank_counts AS (
  SELECT agent_id, count(*) AS run_count FROM period_runs GROUP BY agent_id
  ORDER BY run_count DESC, agent_id LIMIT 5
), rank_names AS (
  SELECT c.agent_id, a.name AS agent_name, c.run_count
  FROM rank_counts c LEFT JOIN control.agent_definition a
    ON a.id = c.agent_id AND a.tenant_id = :tenant_id AND NOT a.is_deleted
)
SELECT jsonb_build_object(
  'resources', jsonb_build_object(
    'enabled_agents', (SELECT count(*) FROM control.agent_definition
      WHERE tenant_id = :tenant_id AND enabled AND NOT is_deleted),
    'enabled_skills', (SELECT count(*) FROM control.skill
      WHERE tenant_id = :tenant_id AND enabled AND NOT is_deleted),
    'enabled_mcps', (SELECT count(*) FROM control.mcp_server
      WHERE tenant_id = :tenant_id AND enabled AND NOT is_deleted),
    'enabled_models', (SELECT count(*) FROM control.model_definition
      WHERE tenant_id = :tenant_id AND enabled AND NOT is_deleted),
    'users', (SELECT count(*) FROM control.platform_user
      WHERE tenant_id = :tenant_id AND NOT is_deleted),
    'active_schedules', (SELECT count(*) FROM task.task_schedule
      WHERE tenant_id = :tenant_id AND status = 'ACTIVE' AND NOT is_deleted)
  ),
  'kpis', (SELECT jsonb_build_object(
    'run_count', r.total, 'run_success_rate', r.success_rate,
    'average_run_duration_ms', r.average_duration, 'active_users', r.active_users,
    'model_request_count', m.total,
    'input_tokens', CASE WHEN m.total = 0 THEN 0 ELSE m.inputs END,
    'output_tokens', CASE WHEN m.total = 0 THEN 0 ELSE m.outputs END,
    'total_tokens', CASE WHEN m.total = 0 THEN 0
      WHEN m.inputs IS NULL AND m.outputs IS NULL THEN NULL
      ELSE coalesce(m.inputs, 0) + coalesce(m.outputs, 0) END,
    'token_reported_request_count', m.reported,
    'token_coverage', 100.0 * m.reported / nullif(m.total, 0)
  ) FROM run_stats r CROSS JOIN model_stats m),
  'activity', jsonb_build_object(
    'active_runs', (SELECT count(*) FROM all_runs
      WHERE status IN ('CREATED','RUNNING','WAITING_TOOL','WAITING_INPUT')),
    'waiting_input_runs', (SELECT count(*) FROM all_runs WHERE status = 'WAITING_INPUT'),
    'waiting_tool_runs', (SELECT count(*) FROM all_runs WHERE status = 'WAITING_TOOL'),
    'queued_tasks', (SELECT count(*) FROM all_tasks WHERE status = 'QUEUED'),
    'running_tasks', (SELECT count(*) FROM all_tasks WHERE status = 'RUNNING'),
    'waiting_tasks', (SELECT count(*) FROM all_tasks
      WHERE status IN ('WAITING_EXTERNAL','WAITING_HUMAN')),
    'overdue_tasks', (SELECT count(*) FROM all_tasks
      WHERE status IN ('QUEUED','RUNNING','WAITING_EXTERNAL','WAITING_HUMAN')
        AND deadline_at <= :now)
  ),
  'attention', jsonb_build_object(
    'failed_runs', (SELECT failed FROM run_stats),
    'failed_tasks', (SELECT count(*) FROM period_tasks WHERE status = 'FAILED'),
    'failed_deliveries', (SELECT total FROM period_failed_deliveries)
  ),
  'trend', jsonb_build_object(
    'runs', (SELECT jsonb_agg(jsonb_build_object('date', c.day::text,
      'total', coalesce(n.total, 0), 'failed', coalesce(f.total, 0)) ORDER BY c.day)
      FROM calendar c LEFT JOIN run_created n USING(day) LEFT JOIN run_failed f USING(day)),
    'tasks', (SELECT jsonb_agg(jsonb_build_object('date', c.day::text,
      'total', coalesce(n.total, 0), 'failed', coalesce(f.total, 0)) ORDER BY c.day)
      FROM calendar c LEFT JOIN task_created n USING(day) LEFT JOIN task_failed f USING(day)),
    'tokens', (SELECT jsonb_agg(jsonb_build_object('date', c.day::text,
      'input_tokens', CASE WHEN d.total IS NULL THEN 0 ELSE d.inputs END,
      'output_tokens', CASE WHEN d.total IS NULL THEN 0 ELSE d.outputs END,
      'model_request_count', coalesce(d.total, 0),
      'token_reported_request_count', coalesce(d.reported, 0)) ORDER BY c.day)
      FROM calendar c LEFT JOIN token_days d USING(day))
  ),
  'status', jsonb_build_object(
    'runs', coalesce((SELECT jsonb_object_agg(status, total) FROM
      (SELECT status, count(*) AS total FROM period_runs GROUP BY status) s), '{{}}'::jsonb),
    'tasks', coalesce((SELECT jsonb_object_agg(status, total) FROM
      (SELECT status, count(*) AS total FROM period_tasks GROUP BY status) s), '{{}}'::jsonb)
  ),
  'agent_ranking', coalesce((SELECT jsonb_agg(jsonb_build_object(
    'agent_id', agent_id, 'agent_name', agent_name, 'run_count', run_count)
    ORDER BY run_count DESC, agent_id) FROM rank_names), '[]'::jsonb),
  'egress', jsonb_build_object(
    'request_count', (SELECT count(*) FROM egress_requests),
    'sent_count', (SELECT count(*) FROM egress_requests WHERE policy_decision IN ('ALLOW','ALLOWED')),
    'completed_count', (SELECT count(*) FROM egress_requests WHERE result_status IN ('OK','COMPLETED','SUCCESS')),
    'failed_count', (SELECT count(*) FROM egress_requests WHERE result_status IN ('FAILED','ERROR','TIMEOUT')),
    'blocked_count', (SELECT count(*) FROM egress_requests WHERE policy_decision IN ('DENY','BLOCKED') OR result_status = 'BLOCKED'),
    'average_latency_ms', (SELECT avg(latency_ms) FROM egress_requests WHERE latency_ms IS NOT NULL),
    'top_targets', coalesce((SELECT jsonb_agg(jsonb_build_object(
      'url', url, 'method', method, 'platform_name', platform_name,
      'request_count', request_count, 'blocked_count', blocked_count)
      ORDER BY request_count DESC, url, method) FROM egress_platforms), '[]'::jsonb)
  )
)
"""
