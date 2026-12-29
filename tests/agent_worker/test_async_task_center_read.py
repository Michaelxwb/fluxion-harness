"""TASK-004: background list filters and shared execution detail projections."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from muad_agent_runtime.infrastructure.models.runtime import Artifact
from muad_agent_worker.api.tasks import detail_payload, list_payloads
from muad_agent_worker.application.agentic.task_query import DbTaskQuery
from muad_agent_worker.application.schedule_read import ScheduleReadService
from muad_agent_worker.application.task_service import _LIST_SKILL, TaskService
from muad_agent_worker.infrastructure.models.task import TaskExecution
from muad_contracts import TaskStatus, TaskType
from sqlalchemy import Text, event, func, inspect, select, update
from sqlalchemy.engine.interfaces import DBAPICursor
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from agent_worker.conftest import TenantContext
from agent_worker.helpers import internal_service_headers, persist_task
from tests.async_tool_helpers import seed_operation
from tests.sql_capture import capture_sql

pytestmark = pytest.mark.integration


async def _seed_background_tree(factory, tenant: str):
    parent, _, _ = await seed_operation(factory, tenant=tenant)
    child_a, _, _ = await seed_operation(factory, tenant=tenant)
    child_b, _, _ = await seed_operation(factory, tenant=tenant)
    async with factory() as session, session.begin():
        await session.execute(
            update(TaskExecution)
            .where(TaskExecution.id == parent.id)
            .values(
                status=TaskStatus.COMPLETED.value,
                task_type=TaskType.BATCH.value,
                result_json={
                    "mode": "BEST_EFFORT",
                    "total": 2,
                    "succeeded": 1,
                    "failed": 1,
                    "cancelled": 0,
                },
                execution_snapshot_json={"skills": [{"name": "客户对账", "risk_level": "normal"}]},
                execution_snapshot_schema_version=3,
                finished_at=datetime.now(UTC),
            )
        )
        await session.execute(
            update(TaskExecution)
            .where(TaskExecution.id == child_a.id)
            .values(
                parent_id=parent.id,
                item_key="customer-a",
                input_json={"target": "客户 A"},
                status=TaskStatus.COMPLETED.value,
                finished_at=datetime.now(UTC),
            )
        )
        await session.execute(
            update(TaskExecution)
            .where(TaskExecution.id == child_b.id)
            .values(
                parent_id=parent.id,
                item_key="customer-b",
                input_json={"customer": "客户 B"},
                status=TaskStatus.FAILED.value,
                error_code="HTTP_401",
                error_message="HTTP 401 Unauthorized\ncheck token",
                finished_at=datetime.now(UTC),
            )
        )
        session.add(
            Artifact(
                tenant_id=tenant,
                task_id=child_a.id,
                conversation_id=None,
                agent_id=child_a.agent_id,
                user_id=child_a.actor_user_id,
                artifact_type="OUTPUT",
                storage_key=f"tasks/{tenant}/{child_a.id}/result.txt",
                media_type="text/plain",
                size=3,
                checksum="sha256:" + "a" * 64,
                metadata_json={"filename": "result.txt", "attempt": child_a.attempt},
            )
        )
    async with factory() as session:
        stored_parent = await session.get(TaskExecution, parent.id)
        stored_child_a = await session.get(TaskExecution, child_a.id)
        stored_child_b = await session.get(TaskExecution, child_b.id)
    assert stored_parent and stored_child_a and stored_child_b
    return stored_parent, stored_child_a, stored_child_b


async def test_background_list_filters_children_and_projects_counts(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    tenant = f"test-{uuid4()}"
    parent, child_a, child_b = await _seed_background_tree(factory, tenant)
    async with factory() as session:
        items, total = await TaskService(session).list(
            tenant, background_only=True, agent_ids=(parent.agent_id,)
        )
        rows = await list_payloads(TaskService(session), tenant, items)

    ids = {row["task_id"] for row in rows}
    assert str(parent.id) in ids
    assert str(child_a.id) not in ids
    assert str(child_b.id) not in ids
    assert total == 1
    row = rows[0]
    assert row["skill_name"] == "客户对账"
    assert row["counts"]["failed"] == 1
    assert row["partial_failure"] is True
    assert row["has_artifacts"] is True


async def test_list_preserves_parent_and_child_rows_and_out_of_range_total(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    tenant = f"test-{uuid4()}"
    parent, success, failed = await _seed_background_tree(factory, tenant)
    async with factory() as session:
        service = TaskService(session)
        rows = await list_payloads(service, tenant, [failed, parent, success])
        with capture_sql(async_tool_database) as reads:
            empty, total = await service.list(tenant, page=2, page_size=3)
            assert await list_payloads(service, tenant, empty) == []
        assert len(reads) == 2

    assert total == 3
    assert [
        (row["task_id"], row["child_total"], row["child_finished"], row["has_artifacts"])
        for row in rows
    ] == [
        (str(failed.id), 0, 0, False),
        (str(parent.id), 2, 2, True),
        (str(success.id), 0, 0, True),
    ]


async def test_list_projects_only_summaries_on_a_tied_page(async_tool_database: AsyncEngine) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    tenant = f"test-{uuid4()}"
    parent, _, _ = await _seed_background_tree(factory, tenant)
    async with factory() as session, session.begin():
        await session.execute(
            update(TaskExecution)
            .where(TaskExecution.tenant_id == tenant)
            .values(create_time=parent.create_time)
        )
    # 原表与页内窄投影都按时间和唯一编号倒序。
    ordered = (
        select(TaskExecution)
        .where(TaskExecution.tenant_id == tenant, TaskExecution.is_deleted.is_(False))
        .order_by(TaskExecution.create_time.desc(), TaskExecution.id.desc())
        .limit(1)
    )
    async with factory() as session, factory() as reference:
        service = TaskService(session)
        for page in (1, 2, 3):
            full = (await reference.scalars(ordered.offset(page - 1))).one()
            items, total = await service.list(tenant, page=page, page_size=1)
            assert total == 3 and [item.id for item in items] == [full.id]
            with pytest.raises(InvalidRequestError, match="raiseload"):
                _ = items[0].idempotency_key
            assert {"lease_owner", "trace_id", "heartbeat_at"} <= inspect(items[0]).unloaded
            assert await list_payloads(service, tenant, items) == await list_payloads(service, tenant, [full])


@pytest.mark.parametrize(("skills", "expected"), [
    ([{"name": "  巡检  ", "key": "backup"}, {"name": "ignored"}], "巡检"),
    ([{"name": "", "key": "  fallback  "}], "fallback"),
    ([{"key": "key-only"}], "key-only"),
    ([{"name": "  ", "key": "ignored"}], None),
    ([{"name": 17, "key": "ignored"}], None),
    ([{"name": False, "key": "fallback"}], "fallback"),
    ([{"key": 9}], None),
    ([None, {"name": "ignored"}], None),
    ({"0": {"name": "ignored"}}, None),
    ([], None),
    (None, None),
])
async def test_list_skill_matches_full_detail_in_the_same_session(
    async_tool_database: AsyncEngine, skills: object, expected: str | None,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    task, _, _ = await seed_operation(factory)
    snapshot = {"skills": skills, "other": {"instructions": "detail only"}}
    first = skills[0] if isinstance(skills, list) and skills else None
    projection = {field: first.get(field) if isinstance(first, dict) else None for field in ("name", "key")}
    async with factory() as writer, writer.begin():
        task.execution_snapshot_json = snapshot
        writer.add(task)
    tenant = task.tenant_id
    async with factory() as session:
        service = TaskService(session)
        items, total = await service.list(tenant)
        assert total == 1
        assert items[0].list_skill == projection
        assert "execution_snapshot_json" in inspect(items[0]).unloaded
        with pytest.raises(InvalidRequestError, match="raiseload"):
            _ = items[0].execution_snapshot_json
        (listed,) = await list_payloads(service, tenant, items)
        full, events, children = await service.detail(tenant, task.id)
        assert full is items[0]
        detail = detail_payload(full, events, children)
        assert detail["execution_snapshot"] == snapshot
        assert detail["skill_name"] == listed["skill_name"] == (expected or f"SKILL {str(task.id)[:8]}")
    async with factory() as session:
        service = TaskService(session)
        full = await service.get(tenant, task.id)
        assert full.execution_snapshot_json == snapshot
        assert detail_payload(full, [], [])["skill_name"] == listed["skill_name"]
        items, _ = await service.list(tenant)
        assert items[0] is full and items[0].list_skill == projection
        assert await list_payloads(service, tenant, items) == [listed]
        assert (await service.get(tenant, task.id)).execution_snapshot_json == snapshot


async def test_list_reads_only_name_and_key_from_large_scoped_snapshot(
    async_tool_database: AsyncEngine,
) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    task, _, _ = await seed_operation(factory)
    tenant = task.tenant_id
    others = [(await seed_operation(factory, tenant=tenant))[0] for _ in range(3)]
    foreign, _, _ = await seed_operation(factory)
    others[0].agent_id = task.agent_id
    others[1].actor_user_id = task.actor_user_id
    others[2].is_deleted = True
    for hidden in (others[2], foreign):
        hidden.agent_id, hidden.actor_user_id = task.agent_id, task.actor_user_id
    task.execution_snapshot_json = {"skills": [{"name": "日报", "key": "report", "prompt": "大" * 32768}]}
    async with factory() as writer, writer.begin():
        writer.add_all([task, *others, foreign])
    statements: list[tuple[str, set[str]]] = []

    def capture(conn: object, cursor: DBAPICursor, statement: str, *args: object) -> None:
        statements.append((statement, {column[0] for column in cursor.description or ()}))

    async with factory() as session:
        service = TaskService(session)
        connection = (await session.connection()).sync_connection
        event.listen(connection, "after_cursor_execute", capture)
        try:
            items, total = await service.list(
                tenant, actor_user_id=task.actor_user_id, agent_ids=[task.agent_id],
            )
            (row,) = await list_payloads(service, tenant, items)
        finally:
            event.remove(connection, "after_cursor_execute", capture)
        assert total == 1 and row["task_id"] == str(task.id) and row["skill_name"] == "日报"
        assert len(statements) == 3
        page_sql, columns = statements[0]
        assert {"id", "snapshot_hash", "create_time"} <= columns and "execution_snapshot_json" not in columns
        assert len(re.findall(r"\btask\.task_execution\b(?!\.)", page_sql)) == 1
        assert re.search(r"jsonb_build_object.*?\bFROM\s+\(\s*SELECT\b", page_sql, re.S)
        _, scope = page_sql.split("WHERE")
        assert {"tenant_id", "is_deleted", "actor_user_id", "agent_id"} <= set(
            re.findall(r"task_execution\.(\w+)", scope.split("LIMIT")[0])
        )
        assert "execution_snapshot_json" not in statements[1][0]
        assert items[0].list_skill == {"name": "日报", "key": "report"}
        full_bytes, projected_bytes = (await session.execute(
            select(
                func.octet_length(TaskExecution.execution_snapshot_json.cast(Text)),
                func.octet_length(_LIST_SKILL.cast(Text)),
            ).where(TaskExecution.tenant_id == tenant, TaskExecution.id == task.id)
        )).one()
    assert full_bytes > 96_000 and 0 < projected_bytes < 100


def _output(task: TaskExecution, logical: UUID, version: int = 1) -> Artifact:
    return Artifact(
        tenant_id=task.tenant_id,
        task_id=task.id,
        logical_file_id=logical,
        version=version,
        artifact_type="OUTPUT",
        storage_key=f"tasks/{task.id}/{logical}/{version}",
        media_type="text/plain",
        size=3,
        checksum="sha256:" + "a" * 64,
        metadata_json={"attempt": task.attempt},
    )


def _hidden_outputs(task: TaskExecution, foreign_tenant: str) -> list[Artifact]:
    zero, hidden, internal, other = (_output(task, uuid4()) for _ in range(4))
    zero.size = 0
    hidden.is_deleted = True
    internal.artifact_type = "TOOL_RESULT"
    other.tenant_id = foreign_tenant
    return [zero, hidden, internal, other]


async def test_page_counts_only_direct_children_and_their_current_outputs(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    tenant = f"test-{uuid4()}"
    parent, child, sibling = await _seed_background_tree(factory, tenant)
    grandchild, _, _ = await seed_operation(factory, tenant=tenant, task_status="CANCELLED")
    deleted, _, _ = await seed_operation(factory, tenant=tenant)
    foreign, _, _ = await seed_operation(factory)
    async with factory() as reader:
        service = TaskService(reader)
        items, _ = await service.list(tenant)
        # 分页之后的提交对关联查询可见。child 上次尝试的文件和孙任务的文件均不能标记 parent。
        async with factory() as writer, writer.begin():
            await writer.execute(
                update(TaskExecution)
                .where(TaskExecution.id == child.id)
                .values(attempt=child.attempt + 1, status="RUNNING")
            )
            grandchild.parent_id = child.id
            deleted.parent_id = foreign.parent_id = parent.id
            deleted.is_deleted = True
            logical = uuid4()
            writer.add_all(
                [
                    grandchild,
                    deleted,
                    foreign,
                    *_hidden_outputs(sibling, foreign.tenant_id),
                    _output(deleted, uuid4()),
                    _output(foreign, uuid4()),
                    _output(grandchild, logical),
                    _output(grandchild, logical, 2),
                    _output(grandchild, uuid4()),
                ]
            )
        rows = await list_payloads(service, tenant, items)
        assert await service.list(tenant, agent_ids=()) == ([], 0)

    facts = {
        row["task_id"]: (row["child_total"], row["child_finished"], row["has_artifacts"]) for row in rows
    }
    assert facts[str(parent.id)] == (2, 1, False)
    assert facts[str(child.id)] == (1, 1, True)
    assert facts[str(grandchild.id)] == (0, 0, True)
    assert facts[str(sibling.id)] == (0, 0, False)


async def test_detail_children_load_only_fields_used_by_both_views(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    tenant = f"test-{uuid4()}"
    parent, first, second = await _seed_background_tree(factory, tenant)
    async with factory() as session:
        task, events, children = await TaskService(session).detail(tenant, parent.id)
        assert [child.id for child in children] == [first.id, second.id]
        for child in children:
            state = inspect(child)
            assert set(state.mapper.column_attrs.keys()) - state.unloaded == {
                "id",
                "status",
                "item_key",
                "create_time",
            }
        with pytest.raises(InvalidRequestError, match="raiseload"):
            _ = children[0].execution_snapshot_json
        payload = detail_payload(task, events, children)
    assert payload["children"] == [
        {
            "task_id": str(t.id),
            "status": t.status,
            "item_key": t.item_key,
            "create_time": t.create_time.isoformat(),
        }
        for t in (first, second)
    ]
    assert (payload["child_total"], payload["child_finished"], payload["has_artifacts"]) == (2, 2, False)


async def test_execution_detail_aggregates_children_and_artifacts(async_tool_database) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    tenant = f"test-{uuid4()}"
    parent, child_a, child_b = await _seed_background_tree(factory, tenant)
    async with factory() as session:
        detail = await ScheduleReadService(session).execution_detail(execution=parent)

    assert detail.agent_id == parent.agent_id
    assert detail.task_type is TaskType.BATCH
    assert detail.skill_name == "客户对账"
    assert detail.counts.failed == 1
    assert detail.partial_failure is True
    assert detail.artifact_total == 1
    assert [item.artifact_id for item in detail.result_artifacts]
    assert detail.children.total == 2
    labels = {item.label for item in detail.children.items}
    assert labels == {"客户 A", "客户 B"}
    failed = next(item for item in detail.children.items if item.status is TaskStatus.FAILED)
    assert failed.error_message_summary == "HTTP 401 Unauthorized"
    assert failed.artifact_count == 0
    success = next(item for item in detail.children.items if item.status is TaskStatus.COMPLETED)
    assert success.artifact_count == 1


async def test_scheduled_summary_scope_order_and_projection(async_tool_database: AsyncEngine) -> None:
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    tenant = f"test-{uuid4()}"
    parent, child, other = await _seed_background_tree(factory, tenant)
    child.agent_id, child.actor_user_id = parent.agent_id, parent.actor_user_id
    child.create_time = parent.create_time
    child.result_json = {"summary": "  ", "text": "  " + "中" * 1001, "answer": "ignored"}
    parent.result_json = {"summary": "  优先  ", "text": "ignored"}
    other.agent_id = parent.agent_id
    alien, _, _ = await seed_operation(factory, tenant=tenant)
    alien.actor_user_id = parent.actor_user_id
    async with factory() as session, session.begin():
        session.add_all([parent, child, other, alien])
    query = DbTaskQuery(
        factory, tenant_id=tenant, actor_user_id=parent.actor_user_id, agent_id=parent.agent_id
    )
    sql: list[str] = []

    def capture(_conn, _cursor, statement: str, *_args) -> None:
        sql.append(statement)

    engine = async_tool_database.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        rows = await query.list_tasks(limit=20)
        assert [row["task_id"] for row in rows] == sorted([str(parent.id), str(child.id)])
        assert {row["task_id"]: row["summary"] for row in rows} == {
            str(parent.id): "优先",
            str(child.id): "中" * 1000,
        }
        assert await query.get_task(child.id) in rows
        for invisible in (other.id, alien.id, uuid4()):
            assert await query.get_task(invisible) is None
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(sql) == 5
    for statement in sql:
        columns = statement.split("FROM", 1)[0]
        assert len(columns.split(",")) == 11
        assert "input_json" not in columns and "snapshot" not in columns


async def test_background_agent_set_keeps_actor_filter_and_rejects_empty_values(
    tenant: TenantContext, client: AsyncClient
) -> None:
    actor, first, second = uuid4(), uuid4(), uuid4()
    selected = await persist_task(tenant, actor_user_id=actor, agent_id=first, source_run_id=uuid4())
    await persist_task(tenant, actor_user_id=actor, source_run_id=uuid4())
    other = await persist_task(tenant, agent_id=second, source_run_id=uuid4())
    auth = internal_service_headers(
        tenant.tenant_id, **{"X-Actor-User-Id": str(actor), "X-Caller-Service": "muad-im-gateway"}
    )
    params = {
        "agent_ids": f"{first},{second}",
        "background_only": "true",
        "actor_user_id": str(other.actor_user_id),
    }
    result = await client.get("/internal/tasks", headers=auth, params=params)
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    assert data["total"] == 1 and data["items"][0]["task_id"] == str(selected.id)
    for invalid in ("", "invalid", f"{first},"):
        rejected = await client.get("/internal/tasks", headers=auth, params={"agent_ids": invalid})
        assert rejected.status_code == 422
