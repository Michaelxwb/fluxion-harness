"""[S-01][E-03] 审计聚合列表 API-01（真实 Console HTTP + 真实 PostgreSQL 四张审计表投影）。

S-01 边界：Browser→Console 聚合查询 HTTP→四张审计表（PostgreSQL）。
E-03 边界：Console 查询参数校验→真实 PostgreSQL。
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from muad_console_platform.infrastructure.db import get_engine, get_session_factory
from muad_console_platform.infrastructure.repositories.audit_query_repository import (
    AuditQueryFilters,
    AuditQueryRepository,
)
from sqlalchemy import TextClause, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from console_platform.conftest import TenantContext, delete_login_audit_rows
from tests.sql_capture import capture_sql

DATE_TIME_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$")

UNIFIED_FIELDS = (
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

# 四张表的审计行 create_time：按分钟错开，保证 ORDER BY occurred_at DESC 结果唯一可断言
OCCURRED_OFFSETS_MINUTES = {"CONFIG": 3, "TOOL": 2, "EGRESS": 1, "MODEL": 0}

_INSERT_AGENT = text(
    """
    INSERT INTO control.agent_definition
        (id, tenant_id, key, name, description, instructions, model_id,
         runtime_config_json, revision, enabled)
    VALUES (:agent_id, :tenant_id, :key, :agent_name, NULL, '', :model_id,
            '{}'::jsonb, 1, true)
    """
)

_INSERT_PLATFORM_USER = text(
    """
    INSERT INTO control.platform_user (id, tenant_id, user_code, display_name, status)
    VALUES (:user_id, :tenant_id, :user_code, :user_name, 'ACTIVE')
    """
)

_INSERT_CONVERSATION = text(
    """
    INSERT INTO runtime.conversation (id, tenant_id, user_id, agent_id)
    VALUES (:conversation_id, :tenant_id, :user_id, :agent_id)
    """
)

_INSERT_RUN = text(
    """
    INSERT INTO runtime.run_record
        (id, tenant_id, conversation_id, user_id, agent_id, status, input_text,
         trace_id, start_time, end_time, cancel_requested)
    VALUES (:run_id, :tenant_id, :conversation_id, :user_id, :agent_id, 'COMPLETED',
            'audit seed', :trace_id, now(), now(), false)
    """
)

_INSERT_CONFIG_AUDIT = text(
    """
    INSERT INTO control.config_audit_log
        (id, tenant_id, actor_user_id, resource_type, resource_id, action,
         before_json, after_json, trace_id, create_time)
    VALUES (:audit_id, :tenant_id, :actor_user_id, 'AGENT', :agent_id, 'UPDATE',
            NULL, NULL, :trace_id, :occurred_at)
    """
)

_INSERT_TOOL_AUDIT = text(
    """
    INSERT INTO runtime.tool_call_audit
        (id, tenant_id, run_id, task_id, conversation_id, tool_call_id, tool_name,
         tool_kind, prepared_args_hash, args_preview_json, status, start_time,
         end_time, latency_ms, create_time)
    VALUES (:audit_id, :tenant_id, :run_id, NULL, :conversation_id, 'call-1',
            'execute_skill', 'SKILL', 'sha256:seed', '{}'::jsonb, 'OK', :occurred_at,
            :occurred_at, 812, :occurred_at)
    """
)

_INSERT_EGRESS_AUDIT = text(
    """
    INSERT INTO runtime.egress_audit
        (id, tenant_id, run_id, task_id, user_id, platform_id, target_type, target,
         operation, method, policy_decision, status_code, result_status, latency_ms,
         create_time)
    VALUES (:audit_id, :tenant_id, :run_id, NULL, :user_id, NULL, 'MCP', :target,
            'mcp.tool', 'POST', 'DENY', NULL, 'DENIED', 12, :occurred_at)
    """
)

_INSERT_MODEL_AUDIT = text(
    """
    INSERT INTO runtime.model_invocation_audit
        (id, tenant_id, run_id, task_id, provider, model, attempt, retry_reason,
         input_tokens, output_tokens, latency_ms, status, create_time)
    VALUES (:audit_id, :tenant_id, :run_id, NULL, 'openai-compatible',
            'qwen3-235b-a22b', 1, 'request_rejected', 1832, 226, 1401, 'ERROR',
            :occurred_at)
    """
)

_CLEANUP_STATEMENTS = (
    "DELETE FROM runtime.tool_call_audit WHERE tenant_id = :tenant_id",
    "DELETE FROM runtime.egress_audit WHERE tenant_id = :tenant_id",
    "DELETE FROM runtime.model_invocation_audit WHERE tenant_id = :tenant_id",
    "DELETE FROM task.task_event WHERE tenant_id IN (:tenant_id, :foreign)",
    "DELETE FROM task.task_execution WHERE tenant_id IN (:tenant_id, :foreign)",
    "DELETE FROM runtime.run_record WHERE tenant_id = :tenant_id",
    "DELETE FROM runtime.conversation WHERE tenant_id = :tenant_id",
    "DELETE FROM control.config_audit_log WHERE tenant_id = :tenant_id",
    "DELETE FROM control.platform_user WHERE tenant_id = :tenant_id",
    "DELETE FROM control.agent_definition WHERE tenant_id = :tenant_id",
)


@dataclass(frozen=True)
class AuditSeed:
    """一个租户内同一条 trace 的四类审计事实（真实 SQL 落库）。"""

    trace_id: str
    account_id: uuid.UUID
    account_name: str
    agent_id: uuid.UUID
    agent_name: str
    user_id: uuid.UUID
    user_name: str
    run_id: uuid.UUID
    egress_target: str


async def _registered_account(session: AsyncSession, tenant_id: str) -> tuple[uuid.UUID, str]:
    row = (
        await session.execute(
            text(
                "SELECT id, display_name FROM control.console_account "
                "WHERE tenant_id = :tenant_id"
            ),
            {"tenant_id": tenant_id},
        )
    ).one()
    return row.id, row.display_name


async def _insert(session: AsyncSession, statement: TextClause, params: dict[str, object]) -> None:
    await session.execute(statement, params)


async def _seed_agent(session: AsyncSession, tenant: TenantContext, seed: AuditSeed) -> None:
    await _insert(
        session,
        _INSERT_AGENT,
        {
            "agent_id": seed.agent_id,
            "tenant_id": tenant.tenant_id,
            "key": f"audit-agent-{seed.agent_id.hex[:8]}",
            "agent_name": seed.agent_name,
            "model_id": tenant.model_id,
        },
    )


async def _seed_platform_user(session: AsyncSession, tenant: TenantContext, seed: AuditSeed) -> None:
    await _insert(
        session,
        _INSERT_PLATFORM_USER,
        {
            "user_id": seed.user_id,
            "tenant_id": tenant.tenant_id,
            "user_code": f"audit-user-{seed.user_id.hex[:8]}",
            "user_name": seed.user_name,
        },
    )


async def _seed_conversation_and_run(
    session: AsyncSession, tenant: TenantContext, seed: AuditSeed
) -> uuid.UUID:
    """落库 conversation 与 run_record（依赖前两行的 agent/user 外键），返回会话 id。"""
    conversation_id = uuid.uuid4()
    await _insert(
        session,
        _INSERT_CONVERSATION,
        {
            "conversation_id": conversation_id,
            "tenant_id": tenant.tenant_id,
            "user_id": seed.user_id,
            "agent_id": seed.agent_id,
        },
    )
    await _insert(
        session,
        _INSERT_RUN,
        {
            "run_id": seed.run_id,
            "tenant_id": tenant.tenant_id,
            "conversation_id": conversation_id,
            "user_id": seed.user_id,
            "agent_id": seed.agent_id,
            "trace_id": seed.trace_id,
        },
    )
    return conversation_id


def _occurred_times() -> dict[str, datetime]:
    base = datetime.now(UTC)
    return {
        audit_type: base - timedelta(minutes=minutes)
        for audit_type, minutes in OCCURRED_OFFSETS_MINUTES.items()
    }


async def _seed_config_audit(
    session: AsyncSession, tenant: TenantContext, seed: AuditSeed, occurred_at: datetime
) -> None:
    await _insert(
        session,
        _INSERT_CONFIG_AUDIT,
        {
            "audit_id": uuid.uuid4(),
            "tenant_id": tenant.tenant_id,
            "actor_user_id": seed.account_id,
            "agent_id": seed.agent_id,
            "trace_id": seed.trace_id,
            "occurred_at": occurred_at,
        },
    )


async def _seed_runtime_audits(
    session: AsyncSession,
    tenant: TenantContext,
    seed: AuditSeed,
    conversation_id: uuid.UUID,
    times: dict[str, datetime],
) -> None:
    await _insert(
        session,
        _INSERT_TOOL_AUDIT,
        {
            "audit_id": uuid.uuid4(),
            "tenant_id": tenant.tenant_id,
            "run_id": seed.run_id,
            "conversation_id": conversation_id,
            "occurred_at": times["TOOL"],
        },
    )
    await _insert(
        session,
        _INSERT_EGRESS_AUDIT,
        {
            "audit_id": uuid.uuid4(),
            "tenant_id": tenant.tenant_id,
            "run_id": seed.run_id,
            "user_id": seed.user_id,
            "target": seed.egress_target,
            "occurred_at": times["EGRESS"],
        },
    )
    await _insert(
        session,
        _INSERT_MODEL_AUDIT,
        {
            "audit_id": uuid.uuid4(),
            "tenant_id": tenant.tenant_id,
            "run_id": seed.run_id,
            "occurred_at": times["MODEL"],
        },
    )


async def _seed(session: AsyncSession, tenant: TenantContext, seed: AuditSeed) -> None:
    """按外键依赖顺序落前置实体，再写入同一 trace 的四类审计事实。"""
    await _seed_agent(session, tenant, seed)
    await _seed_platform_user(session, tenant, seed)
    conversation_id = await _seed_conversation_and_run(session, tenant, seed)

    times = _occurred_times()
    await _seed_config_audit(session, tenant, seed, times["CONFIG"])
    await _seed_runtime_audits(session, tenant, seed, conversation_id, times)


@pytest.fixture
async def audit_seed(client: AsyncClient, tenant: TenantContext) -> AsyncIterator[AuditSeed]:
    session_factory = get_session_factory()
    async with session_factory() as session:
        account_id, account_name = await _registered_account(session, tenant.tenant_id)
    seed = AuditSeed(
        trace_id=f"trace-{uuid.uuid4().hex}",
        account_id=account_id,
        account_name=account_name,
        agent_id=uuid.uuid4(),
        agent_name="Audit Agent",
        user_id=uuid.uuid4(),
        user_name="Audit User",
        run_id=uuid.uuid4(),
        egress_target="customer-service-mgr",
    )
    async with session_factory() as session:
        await delete_login_audit_rows(session, tenant.tenant_id)
        await _seed(session, tenant, seed)
        await session.commit()
    try:
        yield seed
    finally:
        async with session_factory() as session:
            owners = {"tenant_id": tenant.tenant_id, "foreign": f"other-{seed.run_id}"}
            for statement in _CLEANUP_STATEMENTS:
                await session.execute(text(statement), owners)
            await session.commit()


def _headers(tenant: TenantContext) -> dict[str, str]:
    return {"X-Tenant-Id": tenant.tenant_id}


def _by_type(items: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    return {str(item["audit_type"]): item for item in items}


async def _fetch_trace_audits(
    client: AsyncClient, tenant: TenantContext, seed: AuditSeed
) -> dict[str, Any]:
    """[S-01] 按同一 trace 拉取明细视图首页，返回已校验 200 的响应体。"""
    response = await client.get(
        "/api/v1/audits",
        params={
            "trace_id": seed.trace_id,
            "view": "detail",
            "page": 1,
            "page_size": 20,
        },
        headers=_headers(tenant),
    )
    assert response.status_code == 200, response.text
    return response.json()


def _assert_audit_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    assert envelope["code"] == "0"
    for field in ("code", "msg", "data", "trace_id", "request_id", "timestamp"):
        assert field in envelope, f"封套缺字段 {field}"
    page = envelope["data"]
    for field in ("items", "page", "page_size", "total"):
        assert field in page, f"分页封套缺字段 {field}"
    assert page["page"] == 1
    assert page["page_size"] == 20
    assert page["total"] == 4
    return page


def _assert_unified_items(items: list[dict[str, object]], seed: AuditSeed) -> None:
    assert len(items) == 4
    # 四表 UNION ALL + ORDER BY occurred_at DESC
    assert [item["audit_type"] for item in items] == ["MODEL", "EGRESS", "TOOL", "CONFIG"]
    occurred = [str(item["occurred_at"]) for item in items]
    assert occurred == sorted(occurred, reverse=True)

    for item in items:
        for field in UNIFIED_FIELDS:
            assert field in item, f"{item['audit_type']} 缺统一字段 {field}"
        assert item["trace_id"] == seed.trace_id
        assert DATE_TIME_PATTERN.match(str(item["occurred_at"])), item["occurred_at"]
        if item["started_at"] is not None:
            assert DATE_TIME_PATTERN.match(str(item["started_at"])), item["started_at"]
        if item["finished_at"] is not None:
            assert DATE_TIME_PATTERN.match(str(item["finished_at"])), item["finished_at"]
        assert "secret" not in item
        assert "args_preview_json" not in item


def _assert_config_row(row: dict[str, object], seed: AuditSeed) -> None:
    assert row["audit_id"]
    assert row["resource_type"] == "AGENT"
    assert row["resource_id"] == str(seed.agent_id)
    assert row["actor_user_id"] == str(seed.account_id)
    assert row["actor_name"] == seed.account_name
    assert row["agent_id"] is None
    assert row["agent_name"] is None
    assert row["action"] == "UPDATE"
    assert row["result_status"] == "SUCCESS"
    assert row["target"] == f"AGENT/{seed.agent_id}"
    assert row["started_at"] == row["occurred_at"]
    assert row["finished_at"] is None
    assert row["latency_ms"] is None
    # CONFIG 行没有 Run/Task 关联：拆开列填 NULL，由 resource_type/resource_id 承载对象
    assert row["run_id"] is None
    assert row["task_id"] is None


def _assert_tool_row(row: dict[str, object], seed: AuditSeed) -> None:
    assert row["resource_type"] == "TOOL"
    assert row["resource_id"] == str(seed.run_id)
    assert row["actor_user_id"] == str(seed.user_id)
    assert row["actor_name"] == seed.user_name
    assert row["agent_id"] == str(seed.agent_id)
    assert row["agent_name"] == seed.agent_name
    assert row["action"] == "execute_skill"
    assert row["result_status"] == "SUCCESS"  # tool_call_audit.status = OK
    assert row["target"] == "execute_skill"
    assert row["started_at"] is not None
    assert row["finished_at"] is not None
    assert row["latency_ms"] == 812
    # 关联对象拆开暴露：run_id 有值、task_id 为空
    assert row["run_id"] == str(seed.run_id)
    assert row["task_id"] is None


def _assert_egress_row(row: dict[str, object], seed: AuditSeed) -> None:
    assert row["resource_type"] == "MCP"
    # platform_id 为空时回落到 target（设计 §3.3 投影规则）
    assert row["resource_id"] == seed.egress_target
    assert row["actor_user_id"] == str(seed.user_id)
    assert row["actor_name"] == seed.user_name
    assert row["agent_id"] == str(seed.agent_id)
    assert row["agent_name"] == seed.agent_name
    assert row["action"] == "mcp.tool"
    assert row["result_status"] == "DENIED"  # 非 OK/ERROR 原样透出
    assert row["finished_at"] is None
    assert row["latency_ms"] == 12
    assert row["run_id"] == str(seed.run_id)
    assert row["task_id"] is None


def _assert_model_row(row: dict[str, object], seed: AuditSeed) -> None:
    assert row["resource_type"] == "MODEL"
    assert row["resource_id"] == str(seed.run_id)
    assert row["actor_name"] == seed.user_name
    assert row["agent_name"] == seed.agent_name
    assert row["action"] == "openai-compatible/qwen3-235b-a22b"
    assert row["result_status"] == "FAILED"  # status = ERROR 归一
    assert row["target"] == "openai-compatible/qwen3-235b-a22b"
    assert row["finished_at"] is None
    assert row["latency_ms"] == 1401
    assert row["run_id"] == str(seed.run_id)
    assert row["task_id"] is None


async def test_s01_audit_list_projects_four_tables_with_unified_fields(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    """[S-01] 同一 trace 的四类审计经聚合投影后字段归一、可排序分页。"""
    envelope = await _fetch_trace_audits(client, tenant, audit_seed)
    page = _assert_audit_envelope(envelope)
    items: list[dict[str, object]] = page["items"]
    _assert_unified_items(items, audit_seed)

    rows = _by_type(items)
    _assert_config_row(rows["CONFIG"], audit_seed)
    _assert_tool_row(rows["TOOL"], audit_seed)
    _assert_egress_row(rows["EGRESS"], audit_seed)
    _assert_model_row(rows["MODEL"], audit_seed)


async def test_operation_view_collapses_run_events_into_one_row(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    """默认视图将出网摘要附于 Run，出网筛选保留独立记录。"""
    response = await client.get(
        "/api/v1/audits",
        params={"trace_id": audit_seed.trace_id},
        headers=_headers(tenant),
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["total"] == 2

    rows = _by_type(data["items"])
    assert [item["audit_type"] for item in data["items"]] == ["RUN", "CONFIG"]

    run = rows["RUN"]
    for field in UNIFIED_FIELDS:
        assert field in run, f"RUN 缺统一字段 {field}"
    assert run["audit_id"] == str(audit_seed.run_id)
    assert run["resource_type"] == "RUN"
    assert run["resource_id"] == str(audit_seed.run_id)
    assert run["actor_user_id"] == str(audit_seed.user_id)
    assert run["actor_name"] == audit_seed.user_name
    assert run["agent_id"] == str(audit_seed.agent_id)
    assert run["agent_name"] == audit_seed.agent_name
    # 无 channel_json 的 Run 落 WEBCHAT（入口渠道是动作列的唯一来源）
    assert run["action"] == "WEBCHAT"
    assert run["result_status"] == "SUCCESS"
    assert run["trace_id"] == audit_seed.trace_id
    assert run["target"] == f"RUN/{audit_seed.run_id}"
    assert run["run_id"] == str(audit_seed.run_id)
    assert run["task_id"] is None
    assert run["latency_ms"] == 0
    assert DATE_TIME_PATTERN.match(str(run["occurred_at"])), run["occurred_at"]
    assert run["started_at"] == run["occurred_at"]
    assert run["summary"] == "audit seed"
    assert (run["egress_count"], run["egress_blocked_count"]) == (1, 1)
    # 步骤统计归运行详情：列表不再返回 steps / failure
    assert "steps" not in run
    assert "failure" not in run

    config = rows["CONFIG"]
    _assert_config_row(config, audit_seed)
    assert config["summary"] is None

    egress_only = await _page(client, tenant, audit_type="EGRESS", trace_id=audit_seed.trace_id)
    assert egress_only["total"] == 1
    _assert_egress_row(egress_only["items"][0], audit_seed)


async def test_legacy_type_link_without_view_keeps_detail(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    """[NFR-COMPAT-01] 旧链接只带模型/工具类型时仍走明细视图，行为与改造前一致。"""
    response = await client.get(
        "/api/v1/audits", params={"audit_type": "MODEL"}, headers=_headers(tenant)
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["audit_type"] == "MODEL"
    _assert_model_row(data["items"][0], audit_seed)


async def test_view_and_type_conflicts_are_rejected(
    client: AsyncClient, tenant: TenantContext
) -> None:
    """[E-03] 视图与类型冲突、未知视图都显式拒绝，不静默改写。"""
    for params in (
        {"view": "operation", "audit_type": "MODEL"},
        {"view": "operation", "audit_type": "TOOL"},
        {"view": "detail", "audit_type": "RUN"},
        {"view": "bogus"},
        {"view": "operation", "audit_type": "BOGUS"},
    ):
        response = await client.get("/api/v1/audits", params=params, headers=_headers(tenant))
        assert response.status_code == 422, (params, response.text)
        assert response.json()["code"] == "COMMON_VALIDATION_ERROR"
        assert "items" not in (response.json().get("data") or {})


async def test_e03_invalid_filters_are_rejected_without_full_dump(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    """[E-03] 非法枚举与非法时间区间 → COMMON_VALIDATION_ERROR，且不返回未过滤全量。"""
    invalid_status = await client.get(
        "/api/v1/audits",
        params={"result_status": "NOT_A_REGISTERED_STATUS"},
        headers=_headers(tenant),
    )
    assert invalid_status.status_code == 422, invalid_status.text
    body = invalid_status.json()
    assert body["code"] == "COMMON_VALIDATION_ERROR"
    assert "items" not in (body.get("data") or {})

    start = datetime.now(UTC) + timedelta(hours=1)
    end = datetime.now(UTC) - timedelta(hours=1)
    reversed_range = await client.get(
        "/api/v1/audits",
        params={"start_time": start.isoformat(), "end_time": end.isoformat()},
        headers=_headers(tenant),
    )
    assert reversed_range.status_code == 422, reversed_range.text
    body = reversed_range.json()
    assert body["code"] == "COMMON_VALIDATION_ERROR"
    assert "items" not in (body.get("data") or {})

    malformed_range = await client.get(
        "/api/v1/audits",
        params={"start_time": "not-a-timestamp", "end_time": end.isoformat()},
        headers=_headers(tenant),
    )
    assert malformed_range.status_code == 422, malformed_range.text
    assert malformed_range.json()["code"] == "COMMON_VALIDATION_ERROR"

    # 反证：合法查询下有 4 条明细、2 条操作。
    valid = await client.get(
        "/api/v1/audits",
        params={"view": "detail", "page": 1, "page_size": 100},
        headers=_headers(tenant),
    )
    assert valid.status_code == 200, valid.text
    assert valid.json()["data"]["total"] == 4

    operation = await client.get(
        "/api/v1/audits", params={"page": 1, "page_size": 100}, headers=_headers(tenant)
    )
    assert operation.status_code == 200, operation.text
    assert operation.json()["data"]["total"] == 2


async def test_ru02_page_bounds_are_enforced(
    client: AsyncClient, tenant: TenantContext
) -> None:
    """[RULE-02] 分页边界：page_size > 100 与 page < 1 均被拒绝。"""
    too_large = await client.get(
        "/api/v1/audits", params={"page_size": 101}, headers=_headers(tenant)
    )
    assert too_large.status_code == 422
    assert too_large.json()["code"] == "COMMON_VALIDATION_ERROR"

    bad_page = await client.get("/api/v1/audits", params={"page": 0}, headers=_headers(tenant))
    assert bad_page.status_code == 422
    assert bad_page.json()["code"] == "COMMON_VALIDATION_ERROR"


async def test_ru02_type_and_status_filters_narrow_the_projection(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    """[RULE-02] audit_type / result_status 过滤命中归一后的投影列。"""
    only_model = await client.get(
        "/api/v1/audits", params={"audit_type": "MODEL"}, headers=_headers(tenant)
    )
    assert only_model.status_code == 200, only_model.text
    model_page = only_model.json()["data"]
    assert model_page["total"] == 1
    assert model_page["items"][0]["audit_type"] == "MODEL"

    failed = await client.get(
        "/api/v1/audits",
        params={"view": "detail", "result_status": "FAILED"},
        headers=_headers(tenant),
    )
    assert failed.status_code == 200, failed.text
    failed_page = failed.json()["data"]
    assert failed_page["total"] == 1
    assert failed_page["items"][0]["audit_type"] == "MODEL"

    unknown_type = await client.get(
        "/api/v1/audits", params={"audit_type": "BOGUS"}, headers=_headers(tenant)
    )
    assert unknown_type.status_code == 422, unknown_type.text
    assert unknown_type.json()["code"] == "COMMON_VALIDATION_ERROR"


@pytest.mark.parametrize(
    ("field", "expected"),
    [("user_name", 3), ("agent_name", 3), ("agent_id", 4),
     ("user_id", 3), ("account_id", 1), ("trace_id", 4), ("egress_target", 1)],
)
async def test_keyword_matches_names_ids_and_targets(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed,
    field: str, expected: int,
) -> None:
    keyword = str(getattr(audit_seed, field))[1:-1].upper()
    response = await client.get(
        "/api/v1/audits",
        params={"keyword": keyword, "view": "detail"},
        headers=_headers(tenant),
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["total"] == expected


async def test_keyword_combines_with_enum_and_pagination(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed,
) -> None:
    response = await client.get(
        "/api/v1/audits",
        params={"keyword": "audit", "audit_type": "TOOL", "page_size": 1},
        headers=_headers(tenant),
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["audit_type"] == "TOOL"
    response = await client.get(
        "/api/v1/audits", params={"keyword": "' OR 1=1 --"}, headers=_headers(tenant)
    )
    assert response.json()["data"]["total"] == 0


async def test_keyword_export_filters_survive_persistence_and_match_list(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed,
) -> None:
    from muad_console_platform.application.audit_export_service import (
        canonical_filters,
        query_filters_from_canonical,
        to_query_filters,
    )
    from muad_console_platform.application.dto import AuditExportCreateRequest

    payload = AuditExportCreateRequest(export_format="CSV", keyword="AUDIT USER")
    canonical = canonical_filters(to_query_filters(payload))
    assert canonical["keyword"] == "AUDIT USER"
    filters = query_filters_from_canonical(canonical)
    async with get_session_factory()() as session:
        rows = await AuditQueryRepository(session).all_rows(tenant.tenant_id, filters)
    response = await client.get(
        "/api/v1/audits",
        params={"keyword": payload.keyword, "view": "detail"},
        headers=_headers(tenant),
    )
    assert len(rows) == 3
    assert {str(row["audit_id"]) for row in rows} == {
        row["audit_id"] for row in response.json()["data"]["items"]
    }


async def _page(
    client: AsyncClient,
    tenant: TenantContext,
    **params: Any,
) -> dict[str, Any]:
    response = await client.get("/api/v1/audits", params=params, headers=_headers(tenant))
    assert response.status_code == 200, response.text
    return dict(response.json()["data"])


async def test_audit_filter_options_use_matching_data_across_all_pages(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    scope = {"include_filter_options": True, "trace_id": audit_seed.trace_id, "page_size": 1}
    model = await _page(client, tenant, audit_type="MODEL", **scope)
    assert model["filter_options"] == {"resource_types": ["MODEL"], "result_statuses": ["FAILED"]}
    tool = await _page(client, tenant, audit_type="TOOL", **scope)
    assert tool["filter_options"] == {"resource_types": ["TOOL"], "result_statuses": ["SUCCESS"]}

    all_operations = await _page(client, tenant, **scope)
    (first,) = all_operations["items"]
    assert first["audit_type"] == "RUN"
    assert "MODEL" not in all_operations["filter_options"]["resource_types"]
    assert {"RUN", "MCP"} <= set(all_operations["filter_options"]["resource_types"])
    denied = await _page(client, tenant, result_status="DENIED", **scope)
    assert denied["filter_options"]["resource_types"] == ["MCP"]
    mcp = await _page(client, tenant, resource_type="MCP", **scope)
    assert mcp["filter_options"]["result_statuses"] == ["DENIED"]
    outside_scope = await _page(client, tenant, audit_type="MODEL", keyword="absent-probe", **scope)
    assert outside_scope["filter_options"] == {"resource_types": [], "result_statuses": []}


async def test_egress_groups_before_pagination_and_preserves_url_details(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    business_trace_id = uuid.uuid4()
    async with get_session_factory()() as session:
        await session.execute(
            text("""
                INSERT INTO runtime.egress_audit
                    (tenant_id, run_id, user_id, target_type, target, operation,
                     method, policy_decision, status_code, result_status, create_time, business_trace_id)
                VALUES (:tenant, :run, :user, 'HTTP', 'https://example.test', :operation,
                        'GET', :decision, :status, :result, clock_timestamp(),
                        CAST(:business_trace_id AS uuid))
            """),
            [
                {"tenant": tenant.tenant_id, "run": audit_seed.run_id, "user": audit_seed.user_id,
                 "operation": operation, "decision": decision, "status": status, "result": result,
                 "business_trace_id": business_trace_id if decision == "ALLOW" else None}
                for operation, decision, status, result in [
                    ("GET /ping", "DENY", None, "BLOCKED"),
                    ("GET /targets", "ALLOW", 200, "OK"),
                ]
            ],
        )
        await session.commit()
    scope = {"audit_type": "EGRESS", "run_id": str(audit_seed.run_id)}
    grouped = await _page(client, tenant, view="operation", page_size=1, **scope)
    assert grouped["total"] == 1
    (summary,) = grouped["items"]
    assert summary["egress_count"] == 3
    assert summary["result_status"] == "BLOCKED"
    assert "business_trace_id" not in summary
    assert (await _page(client, tenant, view="operation", page_size=1, page=2, **scope))["items"] == []

    detail = await _page(client, tenant, view="detail", **scope)
    assert detail["total"] == 3
    assert {row["action"] for row in detail["items"]} == {"mcp.tool", "GET /ping", "GET /targets"}
    traces = {
        row["action"]: row["business_trace_id"] for row in detail["items"] if "business_trace_id" in row
    }
    assert traces == {"GET /targets": str(business_trace_id)}
    merged = await _page(client, tenant, run_id=str(audit_seed.run_id), page_size=1)
    assert merged["total"] == 1
    (run,) = merged["items"]
    assert run["audit_type"] == "RUN"
    assert run["result_status"] == "SUCCESS"
    assert (run["egress_count"], run["egress_blocked_count"]) == (3, 2)
    by_operation = await _page(client, tenant, run_id=str(audit_seed.run_id), keyword="/targets")
    assert by_operation["total"] == 1 and by_operation["items"][0]["audit_type"] == "EGRESS"
    filtered = await _page(client, tenant, view="operation", keyword="/targets", **scope)
    assert filtered["total"] == 1
    assert filtered["items"][0]["action"] == "GET /targets"


async def test_pagination_semantics_follow_the_view(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    """[B-01] 两个视图各自按行语义分页：总数、页码、行内容不串味。"""
    detail = await _page(
        client, tenant, view="detail", trace_id=audit_seed.trace_id, page=1, page_size=2
    )
    detail_two = await _page(
        client, tenant, view="detail", trace_id=audit_seed.trace_id, page=2, page_size=2
    )
    assert detail["total"] == detail_two["total"] == 4
    assert len(detail["items"]) == len(detail_two["items"]) == 2
    assert {item["audit_id"] for item in detail["items"]}.isdisjoint(
        {item["audit_id"] for item in detail_two["items"]}
    )

    operation = await _page(
        client, tenant, trace_id=audit_seed.trace_id, page=1, page_size=1
    )
    operation_two = await _page(
        client, tenant, trace_id=audit_seed.trace_id, page=2, page_size=1
    )
    assert operation["total"] == operation_two["total"] == 2
    assert len(operation["items"]) == 1
    assert len(operation_two["items"]) == 1
    assert operation_two["items"][0]["audit_type"] == "CONFIG"


async def test_task_only_records_are_not_dropped(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    """[B-02] 只有 task_id 的任务出网记录在默认视图与明细视图都可见，不被静默丢弃。"""
    task_id = uuid.uuid4()
    audit_id = uuid.uuid4()
    async with get_session_factory()() as session:
        await session.execute(
            text(
                """
                INSERT INTO runtime.egress_audit
                    (id, tenant_id, run_id, task_id, user_id, target_type, target,
                     operation, method, policy_decision, status_code, result_status,
                     latency_ms, create_time)
                VALUES (:audit_id, :tenant_id, NULL, :task_id, :user_id, 'MCP',
                        'task-only-target', 'mcp.tool', 'POST', 'ALLOW', 200, 'OK',
                        15, now())
                """
            ),
            {
                "audit_id": audit_id,
                "tenant_id": tenant.tenant_id,
                "task_id": task_id,
                "user_id": audit_seed.user_id,
            },
        )
        await session.commit()

    # 任务出网没有 Run，也就没有 trace：按租户取全量页，不按 trace 过滤
    operation = await _page(client, tenant, page_size=50)
    detail = await _page(client, tenant, view="detail", page_size=50)
    assert str(audit_id) in {str(item["audit_id"]).lower() for item in operation["items"]}
    assert str(task_id) in {str(item["task_id"]).lower() for item in detail["items"]}


async def _seed_task_run(
    tenant_id: str, seed: AuditSeed, *, status: str = "COMPLETED", deleted: bool = False,
    task_id: uuid.UUID | None = None,
) -> uuid.UUID:
    task_id = task_id or uuid.uuid4()
    async with get_session_factory()() as session:
        await session.execute(text("""
            INSERT INTO task.task_execution
                (id, tenant_id, agent_id, actor_user_id, trigger_type, task_type,
                 status, input_json, execution_snapshot_json, snapshot_hash,
                 idempotency_key, started_at, finished_at, is_deleted)
            VALUES (:id, :tenant, :agent, :actor, 'SCHEDULED', 'AGENTIC', :status,
                    '{"prompt":"daily audit summary"}'::jsonb, '{}'::jsonb,
                    'test-hash', :key, now() - interval '5 minutes', now(), :deleted)
        """), {"id": task_id, "tenant": tenant_id, "agent": seed.agent_id,
               "actor": seed.user_id, "status": status, "key": f"audit-task-{task_id}",
               "deleted": deleted})
        await session.commit()
    return task_id


async def _seed_task_requests(tenant_id: str, seed: AuditSeed, task_id: uuid.UUID) -> None:
    async with get_session_factory()() as session:
        await session.execute(text("""
            INSERT INTO runtime.egress_audit
                (tenant_id, run_id, task_id, user_id, target_type, target, operation,
                 method, policy_decision, status_code, result_status, latency_ms)
            VALUES (:tenant, :run, :task, :user, 'HTTP', 'https://example.test',
                    'GET /task-summary', 'GET', 'ALLOW', 200, 'SUCCESS', 10)
        """), [{"tenant": tenant_id, "run": seed.run_id, "task": task_id,
                "user": seed.user_id} for _ in range(3)])
        await session.commit()


@pytest.mark.parametrize("status", [
    "COMPLETED", "FAILED", "CANCELLED", "QUEUED", "RUNNING", "WAITING_EXTERNAL", "WAITING_HUMAN",
])
async def test_task_run_without_network_uses_execution_state(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed, status: str
) -> None:
    task_id = await _seed_task_run(tenant.tenant_id, audit_seed, status=status)
    result = await _page(client, tenant, audit_type="RUN", task_id=str(task_id))
    assert result["total"] == 1
    (task,) = result["items"]
    assert task["audit_type"] == "RUN" and task["resource_type"] == "TASK"
    assert task["task_id"] == task["audit_id"] == str(task_id)
    assert task["run_id"] is None and uuid.UUID(task["trace_id"]).version == 4
    assert task["result_status"] == ("SUCCESS" if status == "COMPLETED" else status)
    assert task["summary"] == "daily audit summary"
    assert task["actor_name"] == audit_seed.user_name
    assert task["agent_name"] == audit_seed.agent_name
    assert task["latency_ms"] == 300000
    assert "egress_count" not in task
    assert (await _page(client, tenant, view="detail", task_id=str(task_id)))["total"] == 0


async def test_failed_task_run_merges_requests_without_overriding_execution_result(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    task_id = await _seed_task_run(
        tenant.tenant_id, audit_seed, status="FAILED", task_id=audit_seed.run_id
    )
    await _seed_task_requests(tenant.tenant_id, audit_seed, task_id)
    for filters in ({}, {"audit_type": "RUN"}, {"result_status": "FAILED"}):
        data = await _page(client, tenant, task_id=str(task_id), **filters)
        assert data["total"] == 1
        (task,) = data["items"]
        assert task["audit_type"] == "RUN" and task["result_status"] == "FAILED"
        assert (task["egress_count"], task["egress_blocked_count"]) == (3, 0)
    # Network records also carry the originating Run; they must not inflate its count.
    run = (await _page(client, tenant, audit_type="RUN", run_id=str(audit_seed.run_id)))["items"][0]
    assert run["egress_count"] == 1
    grouped = await _page(client, tenant, audit_type="EGRESS", task_id=str(task_id))
    assert grouped["total"] == 1 and grouped["items"][0]["egress_count"] == 3
    detail = await _page(client, tenant, audit_type="EGRESS", view="detail", task_id=str(task_id))
    assert detail["total"] == 3
    assert {row["result_status"] for row in detail["items"]} == {"SUCCESS"}


async def test_task_run_filters_pagination_and_tenant_boundaries(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    ids = {await _seed_task_run(tenant.tenant_id, audit_seed) for _ in range(2)}
    deleted = await _seed_task_run(tenant.tenant_id, audit_seed, deleted=True)
    foreign_tenant = f"other-{audit_seed.run_id}"
    foreign = await _seed_task_run(foreign_tenant, audit_seed)
    first = await _page(client, tenant, audit_type="RUN", resource_type="TASK", page_size=1)
    second = await _page(client, tenant, audit_type="RUN", resource_type="TASK", page_size=1, page=2)
    assert first["total"] == second["total"] == 2
    assert {uuid.UUID(first["items"][0]["task_id"]), uuid.UUID(second["items"][0]["task_id"])} == ids
    for task_id in (deleted, foreign):
        assert (await _page(client, tenant, task_id=str(task_id)))["total"] == 0
    request = client.build_request(
        "GET", "/api/v1/audits", headers={"X-Tenant-Id": foreign_tenant},
        params={"task_id": str(foreign), "include_filter_options": True},
    )
    data = (await client.send(request)).raise_for_status().json()["data"]
    assert data["total"] == 0 and data["filter_options"] == {"resource_types": [], "result_statuses": []}
    del request.headers["Cookie"]
    with capture_sql(get_engine(), "task.task_") as queries:
        denied = await client.send(request)
    assert denied.status_code == 401 and denied.json()["code"] == "UNAUTHORIZED" and not queries
    assert (await _page(client, tenant, resource_type="TASK", keyword="daily audit summary"))["total"] == 2
    filtered = await _page(client, tenant, resource_type="TASK", agent_id=str(audit_seed.agent_id))
    assert filtered["total"] == 2
    # Export remains a stream of events; no synthetic RUN records are exported.
    async with get_session_factory()() as session:
        rows = await AuditQueryRepository(session).all_rows(tenant.tenant_id, AuditQueryFilters())
    assert not any(row["audit_type"] == "RUN" for row in rows)


async def test_task_trace_connects_summary_and_calls(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    task_id = await _seed_task_run(tenant.tenant_id, audit_seed)
    await _seed_task_requests(tenant.tenant_id, audit_seed, task_id)
    async with get_session_factory()() as session:
        params = {"tenant": tenant.tenant_id, "task": task_id, "run": audit_seed.run_id}
        await session.execute(text("""
            UPDATE runtime.egress_audit SET business_trace_id = gen_random_uuid()
            WHERE tenant_id = :tenant AND task_id = :task
        """), params)
        await session.execute(text("""
            UPDATE runtime.tool_call_audit SET task_id = :task, run_id = NULL
            WHERE tenant_id = :tenant AND run_id = :run
        """), params)
        await session.execute(text("""
            UPDATE runtime.model_invocation_audit SET task_id = :task, run_id = NULL
            WHERE tenant_id = :tenant AND run_id = :run
        """), params)
        await session.commit()
    (summary,) = (await _page(client, tenant, audit_type="RUN", task_id=str(task_id)))["items"]
    trace_id = summary["trace_id"]
    assert trace_id and trace_id != audit_seed.trace_id
    details = await _page(client, tenant, view="detail", trace_id=trace_id)
    assert details["total"] == 5
    assert {row["audit_type"] for row in details["items"]} == {"TOOL", "MODEL", "EGRESS"}
    assert {row["task_id"] for row in details["items"]} == {str(task_id)}
    business_ids = {row["business_trace_id"] for row in details["items"] if row["audit_type"] == "EGRESS"}
    assert len(business_ids) == 3 and trace_id not in business_ids


async def test_legacy_task_trace_uses_only_its_own_event_evidence(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    task_id = await _seed_task_run(tenant.tenant_id, audit_seed)
    await _seed_task_requests(tenant.tenant_id, audit_seed, task_id)
    async with get_session_factory()() as session:
        params = {"task": task_id, "tenant": tenant.tenant_id}
        await session.execute(text(
            "UPDATE task.task_execution SET trace_id = NULL WHERE id = :task AND tenant_id = :tenant"
        ), params)
        await session.execute(text("""
            INSERT INTO task.task_event
                   (tenant_id, entity_type, entity_id, seq, event_type, trace_id, is_deleted)
            VALUES (:foreign, 'EXECUTION', :task, 1, 'QUEUED', 'foreign-trace', false),
                   (:tenant, 'SCHEDULE', :task, 1, 'CREATED', 'other-source', false),
                   (:tenant, 'EXECUTION', :task, 1, 'QUEUED', 'deleted', true),
                   (:tenant, 'EXECUTION', :task, 2, 'QUEUED', '', false),
                   (:tenant, 'EXECUTION', :task, 3, 'QUEUED', NULL, false)
        """), {**params, "foreign": f"other-{audit_seed.run_id}"})
        await session.commit()
    summary = (await _page(client, tenant, task_id=str(task_id)))["items"][0]
    assert summary["trace_id"] is None
    details = await _page(client, tenant, view="detail", task_id=str(task_id))
    assert details["total"] == 3 and {row["trace_id"] for row in details["items"]} == {None}
    async with get_session_factory()() as session:
        await session.execute(text("""
            INSERT INTO task.task_event (tenant_id, entity_type, entity_id, seq, event_type, trace_id)
            VALUES (:tenant, 'EXECUTION', :task, 5, 'QUEUED', 'later-trace'),
                   (:tenant, 'EXECUTION', :task, 4, 'QUEUED', 'legacy-task-trace')
        """), params)
        await session.commit()
    details = await _page(client, tenant, view="detail", trace_id="legacy-task-trace")
    assert details["total"] == 3
    (summary,) = (await _page(client, tenant, task_id=str(task_id)))["items"]
    assert summary["task_id"] == str(task_id) and summary["trace_id"] == "legacy-task-trace"
    for search in ({"keyword": "legacy-task"}, {"trace_id": "legacy-task-trace"}):
        page = await _page(client, tenant, audit_type="RUN", include_filter_options=True, **search)
        assert page["total"] == 1 and page["items"] == [summary]
        assert page["filter_options"] == {"resource_types": ["TASK"], "result_statuses": ["SUCCESS"]}
    assert (await _page(client, tenant, trace_id="later-trace"))["total"] == 0


async def test_operation_options_are_independent_of_page_and_preserve_empty_trace(
    client: AsyncClient, tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    """空 keyword 不绑定。空 trace_id 精确命中执行空串，不能误取历史追踪号。"""
    empty = await _seed_task_run(tenant.tenant_id, audit_seed, status="FAILED")
    other = await _seed_task_run(tenant.tenant_id, audit_seed)
    at = datetime.now(UTC) - timedelta(minutes=10)
    async with get_session_factory().begin() as session:
        await session.execute(text("""
            UPDATE task.task_execution SET started_at=:at, trace_id=CASE WHEN id=:empty THEN '' END
             WHERE tenant_id=:tenant
        """), {"at": at, "empty": empty, "tenant": tenant.tenant_id})
        await session.execute(text("""
            INSERT INTO task.task_event (tenant_id, entity_type, entity_id, seq, event_type, trace_id)
            SELECT tenant_id, 'EXECUTION', id, 1, 'QUEUED', 'historical'
              FROM task.task_execution WHERE tenant_id=:tenant
        """), {"tenant": tenant.tenant_id})
    scope = {"start_time": at.isoformat(), "end_time": at.isoformat(), "page_size": 15}
    with capture_sql(get_engine(), "task.task_") as unfiltered:
        page = await _page(client, tenant, keyword="", include_filter_options=True, **scope)
    traces = {empty: "", other: "historical"}
    rows = [(uuid.UUID(row["task_id"]), row["trace_id"]) for row in page["items"]]
    assert page["total"] == 2 and rows == sorted(traces.items(), reverse=True)
    with capture_sql(get_engine(), "task.task_") as exact:
        filtered = await _page(client, tenant, trace_id="", include_filter_options=True, **scope)
    assert filtered["total"] == 1 and filtered["items"] == [r for r in page["items"] if r["trace_id"] == ""]
    assert filtered["filter_options"] == {"resource_types": ["TASK"], "result_statuses": ["FAILED"]}
    assert len(unfiltered) == len(exact) == 3
    assert unfiltered[1].rfind("task.task_event") > unfiltered[1].index("OFFSET")
    assert exact[1].rfind("task.task_event") < exact[1].index("OFFSET")
    for idx in (0, 2):  # 计数与选项省去执行回查，出网分支独立。
        assert unfiltered[idx].count("task.task_event") < exact[idx].count("task.task_event")
    with capture_sql(get_engine(), "task.task_") as disabled:
        plain = await _page(client, tenant, **scope)
    assert len(disabled) == 2 and "filter_options" not in plain and plain["items"] == page["items"]
    outside = await _page(client, tenant, resource_type="TASK", result_status="SUCCESS",
                          page=2, page_size=1, include_filter_options=True)
    assert outside["total"] == 1 and outside["items"] == []
    assert outside["filter_options"] == {
        "resource_types": ["AGENT", "RUN", "TASK"], "result_statuses": ["FAILED", "SUCCESS"]
    }


async def test_off_page_malformed_skills_fail_both_count_and_page(
    tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    """首屏只含较新的对话。页外 Task 即使有 prompt，冻结数组异常也必须如实上抛。"""
    task_id = await _seed_task_run(tenant.tenant_id, audit_seed)
    filters = AuditQueryFilters()
    async with get_session_factory()() as session:
        repo = AuditQueryRepository(session)
        first = await repo.page(tenant.tenant_id, filters, 1, 1, view="operation")
        assert first[0]["run_id"] == audit_seed.run_id
        for operation in ("count", "page"):
            with pytest.raises(DBAPIError) as error:
                async with session.begin_nested():
                    await session.execute(text("""
                        UPDATE task.task_execution SET execution_snapshot_json='{"skills":{}}'::jsonb,
                               skill_id=gen_random_uuid()
                         WHERE tenant_id=:tenant AND id=:task
                    """), {"tenant": tenant.tenant_id, "task": task_id})
                    if operation == "count":
                        await repo.count(tenant.tenant_id, filters, view="operation")
                    else:
                        await repo.page(tenant.tenant_id, filters, 1, 1, view="operation")
            assert getattr(error.value.orig, "sqlstate", None) == "22023"
        assert await repo.count(tenant.tenant_id, filters, view="operation") == 3
        assert await repo.page(tenant.tenant_id, filters, 1, 1, view="operation") == first


async def test_task_summary_sources_match_search_and_browse(
    tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    task = await _seed_task_run(tenant.tenant_id, audit_seed)
    skill = uuid.uuid4()
    skills = [{"skill_id": str(uuid.uuid4()), "key": "wrong"}, {"skill_id": str(skill), "key": "frozen"}]
    async with get_session_factory()() as session:
        repo = AuditQueryRepository(session)
        for inputs, snapshot, expected in (
            ({"prompt": "文" * 121, "text": "alt"}, {"skills": skills}, "文" * 120),
            ({"prompt": "", "text": "alternate"}, {"skills": skills}, "alternate"),
            ({"text": ""}, {"skills": skills}, "frozen"),
            ({}, {"skills": []}, None),
            ({}, {}, None),
        ):
            await session.execute(text("""
                UPDATE task.task_execution SET skill_id=:skill, input_json=CAST(:inputs AS jsonb),
                       execution_snapshot_json=CAST(:snapshot AS jsonb) WHERE tenant_id=:tenant AND id=:task
            """), {"skill": skill, "inputs": json.dumps(inputs), "snapshot": json.dumps(snapshot),
                   "tenant": tenant.tenant_id, "task": task})
            filters = AuditQueryFilters(task_id=task)
            rows = await repo.page(tenant.tenant_id, filters, 1, 1, view="operation")
            assert len(rows) == 1 and rows[0]["summary"] == expected
            search = AuditQueryFilters(task_id=task, keyword=expected or "frozen")
            found = await repo.page(tenant.tenant_id, search, 1, 1, view="operation")
            assert found == (rows if expected else [])


async def test_count_page_and_options_use_each_statement_snapshot(
    tenant: TenantContext, audit_seed: AuditSeed
) -> None:
    """跨语句允许看到新提交，不能把 count=0 当作跳过分页或推导选项的依据。"""
    filters = AuditQueryFilters(action="BACKGROUND_TASK")
    async with get_session_factory()() as reader:
        repo = AuditQueryRepository(reader)
        assert await repo.count(tenant.tenant_id, filters, view="operation") == 0
        task = await _seed_task_run(tenant.tenant_id, audit_seed)
        (row,) = await repo.page(tenant.tenant_id, filters, 1, 15, view="operation")
        assert row["task_id"] == task and row["trace_id"]
        async with get_session_factory().begin() as writer:
            await writer.execute(text("""
                UPDATE task.task_execution SET is_deleted=true WHERE tenant_id=:tenant AND id=:task
            """), {"tenant": tenant.tenant_id, "task": task})
        assert await repo.filter_options(tenant.tenant_id, filters, view="operation") == ([], [])


@pytest.fixture
async def operation_groups(tenant: TenantContext, audit_seed: AuditSeed) -> AsyncIterator[AuditSeed]:
    run_id = audit_seed.run_id
    deleted_run = uuid.uuid4()
    task_first, task_last = sorted([uuid.uuid4(), uuid.uuid4()])
    other_tenant = f"test-{uuid.uuid4()}"
    async with get_session_factory()() as session:
        await session.execute(text("""
            INSERT INTO runtime.run_record (id, tenant_id, conversation_id, user_id, agent_id,
                                            status, input_text, trace_id, is_deleted)
            SELECT :deleted_run, tenant_id, conversation_id, user_id, agent_id,
                   status, input_text, trace_id, true
              FROM runtime.run_record WHERE id = :run_id
        """), {"deleted_run": deleted_run, "run_id": run_id})
        await session.execute(text("""
            INSERT INTO task.task_event (tenant_id, entity_type, entity_id, seq, event_type, trace_id)
            VALUES (:foreign, 'EXECUTION', :task, 1, 'QUEUED', 'foreign'),
                   (:tenant, 'EXECUTION', :task, 3, 'QUEUED', 'later'),
                   (:tenant, 'EXECUTION', :task, 2, 'QUEUED', 'historical')
        """), {"foreign": f"other-{run_id}", "task": run_id, "tenant": tenant.tenant_id})
        await session.execute(text("""
            INSERT INTO runtime.egress_audit
                   (id, tenant_id, run_id, task_id, user_id, operation, result_status, is_deleted,
                    target_type, target, policy_decision, create_time)
            VALUES (:id, :tenant, :run, :task, :user, :action, :status, :deleted, 'HTTP', 'egress.test',
                    :decision, now() + make_interval(mins => :offset))
        """), [
            {"id": audit_id, "tenant": owner, "run": run, "task": task, "user": audit_seed.user_id,
             "action": action, "status": status, "deleted": deleted, "offset": offset,
             "decision": "DENY" if status in {"BLOCKED", "DENIED"} else "ALLOW"}
            for audit_id, owner, run, task, action, status, deleted, offset in [
                (uuid.uuid4(), tenant.tenant_id, run_id, None, "WEBCHAT", "OK", False, 1),
                (task_first, tenant.tenant_id, run_id, run_id, "task-blocked", "BLOCKED", False, 2),
                (task_last, tenant.tenant_id, run_id, run_id, "task-latest", "OK", False, 2),
                (uuid.uuid4(), tenant.tenant_id, run_id, run_id, "task-denied", "DENIED", False, 1),
                (uuid.uuid4(), tenant.tenant_id, run_id, run_id, "task-failed", "FAILED", False, 0),
                (uuid.uuid4(), tenant.tenant_id, deleted_run, None, "orphan", "OK", False, 3),
                (uuid.uuid4(), tenant.tenant_id, run_id, None, "deleted", "BLOCKED", True, 4),
                (uuid.uuid4(), other_tenant, run_id, None, "foreign", "BLOCKED", False, 4),
            ]
        ])
        await session.commit()
    try:
        yield audit_seed
    finally:
        async with get_session_factory()() as session:
            await session.execute(
                text("DELETE FROM runtime.egress_audit WHERE tenant_id = :tenant_id"),
                {"tenant_id": other_tenant},
            )
            await session.commit()


@pytest.mark.integration
async def test_operation_group_ownership_and_page_boundaries(
    client: AsyncClient, tenant: TenantContext, operation_groups: AuditSeed
) -> None:
    first, second, empty = [
        await _page(client, tenant, page=page, page_size=2, include_filter_options=page == 1)
        for page in (1, 2, 3)
    ]
    assert first["total"] == second["total"] == empty["total"] == 4
    assert empty["items"] == []
    assert first["filter_options"]["result_statuses"] == ["BLOCKED", "DENIED", "FAILED", "SUCCESS"]
    orphan, task = first["items"]
    run, config = second["items"]
    assert (orphan["audit_type"], orphan["action"]) == ("EGRESS", "orphan")
    assert (config["audit_type"], config["resource_id"]) == ("CONFIG", str(operation_groups.agent_id))
    assert (run["audit_type"], run["result_status"]) == ("RUN", "SUCCESS")
    assert run["audit_id"] == str(operation_groups.run_id)
    assert task["run_id"] == task["task_id"] == run["audit_id"]
    # 归属 UUID 相同但缺失执行行时，按请求 task_id 取历史证据，不能借用对话的追踪号。
    assert orphan["trace_id"] == run["trace_id"] == operation_groups.trace_id
    assert task["trace_id"] == "historical"
    assert (task["audit_type"], task["action"], task["result_status"]) == ("EGRESS", "task-latest", "BLOCKED")
    assert (task["egress_count"], task["egress_blocked_count"]) == (4, 2)
    assert (run["egress_count"], run["egress_blocked_count"]) == (2, 1)
    assert (await _page(client, tenant, trace_id="historical"))["items"] == [task]

    detail = {"view": "detail", "audit_type": "EGRESS"}
    run_calls = await _page(client, tenant, run_id=run["audit_id"], **detail)
    task_calls = await _page(client, tenant, task_id=task["task_id"], **detail)
    assert [item["action"] for item in run_calls["items"]] == ["WEBCHAT", "mcp.tool"]
    assert [item["action"] for item in task_calls["items"]] == [
        "task-latest", "task-blocked", "task-denied", "task-failed"
    ]
    assert {item["trace_id"] for item in task_calls["items"]} == {"historical"}
    assert task_calls["items"][0]["audit_id"] == task["audit_id"]


@pytest.mark.integration
async def test_operation_filters_apply_before_egress_aggregation(
    client: AsyncClient, tenant: TenantContext, operation_groups: AuditSeed
) -> None:
    denied = await _page(client, tenant, keyword=operation_groups.egress_target)
    (item,) = denied["items"]
    assert denied["total"] == 1
    assert (item["audit_type"], item["action"], item["result_status"]) == ("EGRESS", "mcp.tool", "DENIED")
    assert "egress_count" not in item and "egress_blocked_count" not in item

    webchat = await _page(client, tenant, action="WEBCHAT")
    (run,) = webchat["items"]
    assert webchat["total"] == 1 and run["audit_id"] == str(operation_groups.run_id)
    assert (run["egress_count"], run["egress_blocked_count"]) == (1, 0)

    blocked = await _page(client, tenant, result_status="BLOCKED")
    (task,) = blocked["items"]
    assert blocked["total"] == 1 and task["action"] == "task-blocked"
    assert task["result_status"] == "BLOCKED" and task["trace_id"] == "historical"
    assert "egress_count" not in task

    task_id = await _seed_task_run(tenant.tenant_id, operation_groups, task_id=operation_groups.run_id)
    async with get_session_factory().begin() as session:
        await session.execute(
            text("UPDATE task.task_execution SET trace_id='' WHERE tenant_id=:tenant AND id=:task"),
            {"tenant": tenant.tenant_id, "task": task_id},
        )
    # 仅筛受阻请求时，成功的执行未并入列表，空串仍阻止历史回退。
    replay = await _page(client, tenant, result_status="BLOCKED")
    assert replay["items"] == [{**task, "trace_id": ""}]
