"""B-124：Worker Admin API 的权限域与契约（设计 API-17）。

真实边界：真实内部 HTTP（ASGI）→ Admin guard → TaskService → 真实 PostgreSQL；
浏览器不直接访问 Worker，缺内部身份一律 FORBIDDEN。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import AsyncClient
from muad_agent_worker.infrastructure.db import get_engine
from sqlalchemy import event

from agent_worker.conftest import TenantContext
from agent_worker.helpers import persist_task

INTERNAL_HEADER = "X-Internal-Service"
TENANT_HEADER = "X-Tenant-Id"
TOKEN = "test-internal-service-token"


@pytest.fixture(autouse=True)
def internal_service_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", TOKEN)


def _admin_headers(tenant_id: str) -> dict[str, str]:
    return {INTERNAL_HEADER: TOKEN, TENANT_HEADER: tenant_id}


async def test_b124_missing_internal_identity_is_forbidden(client: AsyncClient) -> None:
    response = await client.get("/internal/admin/tasks")
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"

    wrong = await client.get("/internal/admin/tasks", headers={INTERNAL_HEADER: "wrong"})
    assert wrong.status_code == 403


async def test_b124_admin_list_and_cancel_contract(
    client: AsyncClient, tenant: TenantContext
) -> None:
    first = await persist_task(tenant)
    second = await persist_task(tenant, status="QUEUED")
    headers = _admin_headers(tenant.tenant_id)

    listed = await client.get("/internal/admin/tasks", headers=headers)
    assert listed.status_code == 200, listed.text
    data = listed.json()["data"]
    assert data["total"] == 2
    assert {item["task_id"] for item in data["items"]} == {str(first.id), str(second.id)}
    assert {"page", "page_size", "total", "items"} <= set(data)

    detail = await client.get(f"/internal/admin/tasks/{first.id}", headers=headers)
    assert detail.status_code == 200, detail.text
    detail_data = detail.json()["data"]
    assert detail_data["task_id"] == str(first.id)
    assert detail_data["timeline"] == []
    assert detail_data["children"] == []
    assert detail_data["snapshot_hash"]

    cancelled = await client.post(f"/internal/admin/tasks/{first.id}/cancel", headers=headers)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"] == {
        "task_id": str(first.id),
        "status": "CANCELLED",
        "cancel_requested": True,
    }
    assert "CANCELLING" not in cancelled.text

    replay = await client.post(f"/internal/admin/tasks/{first.id}/cancel", headers=headers)
    assert replay.json()["data"]["status"] == "CANCELLED"


async def test_tied_tasks_have_one_position_across_pages(client: AsyncClient, tenant: TenantContext) -> None:
    """与 B-02 相同的 40 条同刻任务，按不同翻页方向核对完整编号和两个时间边界。"""
    actor = uuid4()
    at = datetime.now(UTC)
    times = [at - timedelta(seconds=1), *([at] * 40), at + timedelta(seconds=1)]
    tasks = [await persist_task(tenant, actor_user_id=actor, create_time=ts) for ts in times]
    expected = [str(t.id) for t in sorted(tasks, key=lambda t: (t.create_time, t.id), reverse=True)]
    for path in ("/internal/admin/tasks", "/internal/tasks"):
        headers = _admin_headers(tenant.tenant_id)
        if path == "/internal/tasks":
            headers["X-Actor-User-Id"] = str(actor)
        for page in (1, 2, 3, 4, 3, 2, 1):
            response = await client.get(path, headers=headers, params={"page": page, "page_size": 15})
            assert response.status_code == 200
            data = response.json()["data"]
            assert data["total"] == len(expected)
            assert [item["task_id"] for item in data["items"]] == expected[(page - 1) * 15:page * 15]


async def test_b124_admin_list_filters_by_task_id_keyword(
    client: AsyncClient, tenant: TenantContext
) -> None:
    wanted = await persist_task(tenant)
    await persist_task(tenant)
    fragment = str(wanted.id)[:8]

    listed = await client.get(
        "/internal/admin/tasks",
        headers=_admin_headers(tenant.tenant_id),
        params={"keyword": fragment},
    )

    assert listed.status_code == 200, listed.text
    data = listed.json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["task_id"] == str(wanted.id)


async def test_b124_cross_tenant_access_is_not_found(
    client: AsyncClient, tenant: TenantContext
) -> None:
    task = await persist_task(tenant, finished_at=datetime.now(UTC), status="COMPLETED")
    headers = _admin_headers("test-other-tenant")

    detail = await client.get(f"/internal/admin/tasks/{task.id}", headers=headers)
    assert detail.status_code == 404
    assert detail.json()["code"] == "COMMON_NOT_FOUND"

    cancel = await client.post(f"/internal/admin/tasks/{task.id}/cancel", headers=headers)
    assert cancel.status_code == 404

    listed = await client.get("/internal/admin/tasks", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["data"]["total"] == 0


async def test_b124_admin_query_filters_match_internal_contract(
    client: AsyncClient, tenant: TenantContext
) -> None:
    scheduled = await persist_task(tenant, trigger_type="SCHEDULED")
    await persist_task(tenant, trigger_type="IMMEDIATE")
    headers = _admin_headers(tenant.tenant_id)

    filtered = await client.get(
        "/internal/admin/tasks", headers=headers, params={"trigger_type": "SCHEDULED"}
    )
    assert filtered.status_code == 200
    assert [item["task_id"] for item in filtered.json()["data"]["items"]] == [str(scheduled.id)]


async def test_cancelled_batch_detail_counts_actual_children(
    client: AsyncClient, tenant: TenantContext
) -> None:
    parent = await persist_task(tenant, task_type="BATCH", status="CANCELLED", result_json=None)
    for index, status in enumerate(("COMPLETED", "FAILED", "CANCELLED", "CANCELLED")):
        await persist_task(
            tenant, parent_id=parent.id, root_id=parent.id, item_key=str(index), status=status
        )
    response = await client.get(
        f"/internal/admin/tasks/{parent.id}", headers=_admin_headers(tenant.tenant_id)
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["counts"] == {"total": 4, "succeeded": 1, "failed": 1, "cancelled": 2}
    assert data["partial_failure"] is False


@pytest.mark.parametrize("path", ["/internal/admin/tasks", "/internal/tasks"])
async def test_list_reports_child_progress_without_n_plus_one(
    client: AsyncClient, tenant: TenantContext, path: str
) -> None:
    """本人和管理端共用分页、总数、关联读取。空页跳过最后一条。"""
    parent = await persist_task(tenant, task_type="BATCH", status="RUNNING")
    for item_key, status in (("a", "COMPLETED"), ("b", "FAILED"), ("c", "RUNNING")):
        await persist_task(
            tenant,
            parent_id=parent.id,
            root_id=parent.id,
            item_key=item_key,
            status=status,
            actor_user_id=parent.actor_user_id,
        )
    solo = await persist_task(tenant, status="QUEUED", actor_user_id=parent.actor_user_id)
    headers = _admin_headers(tenant.tenant_id)
    if path == "/internal/tasks":
        headers["X-Actor-User-Id"] = str(parent.actor_user_id)

    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", _record)
    try:
        listed = await client.get(path, headers=headers)
        assert len(statements) == 3, statements
        statements.clear()
        empty = await client.get(path, headers=headers, params={"page": 2})
        assert len(statements) == 2, statements
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    assert listed.status_code == 200, listed.text
    assert empty.json()["data"] == {"items": [], "page": 2, "page_size": 20, "total": 5}
    items = {item["task_id"]: item for item in listed.json()["data"]["items"]}
    assert items[str(parent.id)]["child_total"] == 3
    assert items[str(parent.id)]["child_finished"] == 2
    # 无子任务的行必须回 0/0，而不是缺键（前端 `undefined/total` 会渲染成 NaN）。
    assert items[str(solo.id)]["child_total"] == 0
    assert items[str(solo.id)]["child_finished"] == 0
