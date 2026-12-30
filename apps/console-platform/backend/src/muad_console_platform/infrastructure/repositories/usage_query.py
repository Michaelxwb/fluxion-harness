"""Tenant-scoped usage facts. Join Skill evidence only after reducing attempts to Runs."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

BOUNDS = (0, 750, 3000, 7500, 15000, 35000, 75000)
BAND_CASE = (
    "CASE WHEN missing_input = 0 AND inputs IS NOT NULL THEN CASE "
    + " ".join(f"WHEN inputs >= {lower} THEN {index}" for index, lower in reversed(list(enumerate(BOUNDS))))
    + " END END"
)

CANDIDATES = """
WITH candidates AS (
 SELECT r.id AS run_id, r.trace_id, r.create_time, r.status, r.user_id, r.agent_id,
        r.task_family, coalesce(r.channel_json->>'type', 'WEBCHAT') AS channel_type,
        coalesce(u.display_name,u.user_code,r.user_id::text) AS user_name,
        coalesce(g.name,r.agent_id::text) AS agent_name
 FROM runtime.run_record r
 LEFT JOIN control.platform_user u ON u.id=r.user_id AND u.tenant_id=r.tenant_id AND NOT u.is_deleted
 LEFT JOIN control.agent_definition g ON g.id=r.agent_id AND g.tenant_id=r.tenant_id AND NOT g.is_deleted
 WHERE r.tenant_id=:tenant AND NOT r.is_deleted AND r.create_time>=:since AND r.create_time<:until
 AND (:agent='' OR r.agent_id::text=:agent) AND (:status='' OR r.status=:status)
 AND (:user_keyword='' OR r.user_id::text=:user_keyword
      OR strpos(lower(u.display_name),lower(:user_keyword))>0
      OR strpos(lower(u.user_code),lower(:user_keyword))>0)
 AND (:agent_keyword='' OR r.agent_id::text=:agent_keyword
      OR strpos(lower(g.name),lower(:agent_keyword))>0)
 AND (:q='' OR r.id::text=:q OR r.trace_id=:q OR r.user_id::text=:q
      OR strpos(lower(u.display_name),lower(:q))>0 OR strpos(lower(u.user_code),lower(:q))>0)
)
"""
ATTEMPTS = (
    """, facts AS (
 SELECT c.*, a.inputs, a.outputs, a.cached, a.covered,
        coalesce(a.missing_input,1) missing_input, coalesce(a.missing_output,1) missing_output,
        coalesce(inputs,0)+coalesce(outputs,0) AS known_total,
        """
    + BAND_CASE
    + """ AS band,
        to_char(c.create_time AT TIME ZONE :zone,'YYYY-MM-DD HH24') AS slot
 FROM candidates c CROSS JOIN LATERAL (
 SELECT sum(input_tokens)::bigint inputs, sum(output_tokens)::bigint outputs,
        sum(cached_tokens)::bigint cached,
        (sum(input_tokens) FILTER (WHERE cached_tokens IS NOT NULL))::bigint covered,
        greatest(1,count(*)) - count(input_tokens) missing_input,
        greatest(1,count(*)) - count(output_tokens) missing_output
 FROM runtime.model_invocation_audit a
 WHERE a.run_id=c.run_id AND a.tenant_id=:tenant AND NOT a.is_deleted
       AND a.dispatched IS DISTINCT FROM FALSE
 ) a
)
"""
)

FACTS = CANDIDATES + ATTEMPTS

SKILLS = """
, links AS (
 SELECT e.run_id,e.payload_json->>'skill_id' skill_id
 FROM runtime.canonical_event e JOIN candidates c ON c.run_id=e.run_id
 JOIN runtime.tool_call_audit a ON a.tenant_id=e.tenant_id AND a.run_id=e.run_id
      AND a.tool_call_id=e.payload_json->>'tool_call_id' AND NOT a.is_deleted
 WHERE e.tenant_id=:tenant AND NOT e.is_deleted AND e.event_type='TOOL_CALL_STARTED'
 AND e.payload_json->>'skill_id' IS NOT NULL
 AND a.execution_status IN ('COMPLETED','FAILED','CANCELLED','TIMED_OUT')
 UNION
 SELECT o.run_id,t.skill_id::text
 FROM runtime.tool_operation o JOIN candidates c ON c.run_id=o.run_id
 JOIN task.task_execution t ON t.id=o.task_id AND t.tenant_id=o.tenant_id AND NOT t.is_deleted
 WHERE o.tenant_id=:tenant AND NOT o.is_deleted AND t.started_at IS NOT NULL AND t.skill_id IS NOT NULL
)
"""
SKILL_JOIN = """
 JOIN links l ON l.run_id=f.run_id
 LEFT JOIN control.skill s ON s.tenant_id=:tenant AND s.id::text=l.skill_id AND NOT s.is_deleted
"""
GROUPS = {
    "user": ("f.user_id::text", "f.user_name"),
    "agent": ("f.agent_id::text", "f.agent_name"),
    "skill": ("l.skill_id", "coalesce(s.name,l.skill_id)"),
}
TOTALS = """
 count(*) AS requests, sum(inputs)::bigint inputs, sum(outputs)::bigint outputs,
 sum(cached)::bigint cached, sum(covered)::bigint covered,
 sum(missing_input)::bigint missing_input, sum(missing_output)::bigint missing_output,
 sum(known_total)::bigint known_total
"""
BAND_FILTER = "(:band=-1 OR band=:band)"
FILTERS = BAND_FILTER + " AND (:slot='' OR slot=:slot)"


def result_sql(dimension: str, group: str) -> str:
    by = group or dimension
    prefix = FACTS + (SKILLS if by == "skill" else "")
    source = " FROM facts f " + (SKILL_JOIN if by == "skill" else "")
    conditions = " WHERE " + FILTERS
    if group:
        conditions += " AND " + GROUPS[group][0] + "=:group_id"
    if dimension == "run":
        query = "SELECT f.*" + source + conditions
        order = "known_total DESC, create_time DESC, run_id"
    else:
        key, name = GROUPS[dimension]
        query = f"SELECT {key} group_id, {name} name, {TOTALS}" + source + conditions + " GROUP BY 1,2"
        order = "known_total DESC, group_id"
    return (
        prefix
        + f"""
    , results AS ({query}), page_rows AS (
        SELECT * FROM results ORDER BY {order} LIMIT :limit OFFSET :offset
    )
    SELECT (SELECT count(*) FROM results) AS total,
           coalesce(jsonb_agg(page_rows ORDER BY {order}), '[]'::jsonb) AS items FROM page_rows
    """
    )


async def usage_results(
    session: AsyncSession, params: dict[str, object], dimension: str, group: str, page: int, size: int
) -> dict[str, object]:
    statement = text(result_sql(dimension, group))
    result = await session.execute(statement, {**params, "limit": size, "offset": (page - 1) * size})
    return dict(result.mappings().one(), page=page, page_size=size)


async def buckets(session: AsyncSession, params: dict[str, object]) -> list[dict[str, object]]:
    statement = text(
        FACTS + f"SELECT slot, band, {TOTALS} FROM facts WHERE {BAND_FILTER} GROUP BY slot, band"
    )
    return [dict(row) for row in (await session.execute(statement, params)).mappings()]


async def export_rows(
    session: AsyncSession, params: dict[str, object], limit: int,
) -> list[dict[str, object]]:
    query = text(
        FACTS + """
        , export_runs AS (
            SELECT * FROM facts ORDER BY create_time, run_id LIMIT :limit
        )
        SELECT r.*, message.user_message
        FROM export_runs r
        LEFT JOIN LATERAL (
            SELECT e.payload_json->>'text' AS user_message
            FROM runtime.canonical_event e
            WHERE e.tenant_id=:tenant AND e.run_id=r.run_id
                  AND e.event_type='USER_MESSAGE' AND NOT e.is_deleted
            ORDER BY e.seq
            LIMIT 1
        ) message ON true
        ORDER BY r.create_time, r.run_id
        """
    )
    result = await session.execute(query, {**params, "limit": limit})
    return [dict(row) for row in result.mappings()]
