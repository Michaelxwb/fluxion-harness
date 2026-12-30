"""Execution-export repository: full chain, task tree, snapshot and section degradation.

Covers B-01 / B-02 / B-03 / E-04 against real PostgreSQL. The repository must own the
first statement of the request so the repeatable-read snapshot is established before
any section is read.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import replace

import pytest
import sqlalchemy as sa
from muad_console_platform.application.execution_diagnosis import build_diagnosis
from muad_console_platform.application.execution_export_render import render_report
from muad_console_platform.application.execution_export_settings import ExecutionExportSettings
from muad_console_platform.application.execution_export_view import build_report
from muad_console_platform.infrastructure.db import get_engine
from muad_console_platform.infrastructure.repositories import execution_export_repository as exports
from muad_console_platform.infrastructure.repositories.execution_export_repository import (
    ExecutionExportRepository,
    ExportSection,
)
from sqlalchemy.orm import ORMExecuteState

from console_platform.conftest import TenantContext
from tests.console_platform.execution_export_fixtures import (
    _run,
    _seed_event,
    _seed_task,
    cleanup_execution_export_rows,  # noqa: F401
    repo_session,
    seed_child_task,
    seed_event_payload,
    seed_task_event,
)
from tests.console_platform.test_runs_api import _seed_operation
from tests.sql_capture import capture_sql

pytestmark = pytest.mark.usefixtures("cleanup_execution_export_rows")


@pytest.mark.asyncio
async def test_b01_exports_all_non_delta_events(tenant: TenantContext) -> None:
    """B-01: the full non-delta chain is exported, independent of the UI 200 cap."""
    seed = await _run(tenant, status="FAILED", error_code="RUN_NO_PROGRESS")
    async with repo_session()() as seed_session:
        async with seed_session.begin():
            for seq in range(1, 251):
                await _seed_event(seed_session, tenant, seed, seq=seq, event_type="TOOL_CALL")
            await _seed_event(seed_session, tenant, seed, seq=251, event_type="ASSISTANT_DELTA")

            await seed_session.execute(
                sa.text(
                    "INSERT INTO runtime.artifact (tenant_id,run_id,artifact_type,storage_key,"
                    "media_type,size,checksum) VALUES (:tenant,:run,'OUTPUT',:key,'text/plain',1,:checksum)"
                ),
                {"tenant": tenant.tenant_id, "run": seed.run_id,
                 "key": str(uuid.uuid4()), "checksum": "sha256:" + "a" * 64},
            )

    async with repo_session()() as session:
        bundle = await ExecutionExportRepository(session).run_bundle(tenant.tenant_id, seed.run_id)

    assert bundle is not None
    assert len(bundle.sections["runtime.artifact"].rows) == 1
    events = bundle.sections["runtime.canonical_event"]
    assert events.status == "ok"
    assert len(events.rows) == 250
    assert all(row["event_type"] != "ASSISTANT_DELTA" for row in events.rows)
    assert bundle.truncation["truncated"] is False


@pytest.mark.asyncio
async def test_b02_batch_children_are_collected(tenant: TenantContext) -> None:
    """B-02: the recursive task tree is collected; failed child events are included."""
    seed = await _run(tenant, status="FAILED", error_code="RUN_NO_PROGRESS")
    async with repo_session()() as seed_session:
        async with seed_session.begin():
            parent_id = await _seed_task(seed_session, tenant, seed, status="FAILED")
            failed_child = await seed_child_task(
                seed_session, tenant, seed, parent_id=parent_id, status="FAILED"
            )
            ok_child = await seed_child_task(
                seed_session, tenant, seed, parent_id=parent_id, status="COMPLETED"
            )
            await seed_task_event(
                seed_session,
                tenant,
                task_id=failed_child,
                trace_id=f"trace-{uuid.uuid4().hex}",
            )

    async with repo_session()() as session:
        bundle = await ExecutionExportRepository(session).run_bundle(tenant.tenant_id, seed.run_id)

    assert bundle is not None
    tasks = bundle.sections["task.task_execution"]
    assert tasks.status == "ok", tasks.error_message
    task_ids = {row["id"] for row in tasks.rows}
    assert str(parent_id) in task_ids or parent_id in task_ids
    assert str(failed_child) in task_ids or failed_child in task_ids
    assert str(ok_child) in task_ids or ok_child in task_ids

    events = bundle.sections["task.task_event"]
    assert events.status == "ok"
    assert any(
        row.get("entity_type") == "EXECUTION"
        and (row.get("entity_id") == str(failed_child) or row.get("entity_id") == failed_child)
        for row in events.rows
    )


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_task_bundle_without_source_run_collects_task_events_and_artifacts(
    tenant: TenantContext,
) -> None:
    """定时 Task 没有 source_run_id：task_event/产物/审计仍必须进入导出包。"""
    seed = await _run(tenant, status="FAILED", error_code="TASK_NO_PROGRESS")
    async with repo_session()() as seed_session:
        async with seed_session.begin():
            task_id = await _seed_task(seed_session, tenant, seed, status="FAILED")
            await seed_session.execute(
                sa.text("UPDATE task.task_execution SET source_run_id = NULL WHERE id = :id"),
                {"id": task_id},
            )
            await seed_task_event(seed_session, tenant, task_id=task_id, seq=1, event_type="TOOL_CALL")
            await seed_session.flush()
            await seed_session.execute(
                sa.text(
                    "INSERT INTO runtime.artifact"
                    " (id, tenant_id, run_id, task_id, conversation_id, agent_id, user_id,"
                    "  artifact_type, logical_file_id, version, storage_key, media_type, size,"
                    "  checksum, metadata_json)"
                    " VALUES (:id, :tenant_id, NULL, :task_id, NULL, :agent_id, :user_id,"
                    "  'OUTPUT', :logical_file_id, 1, :storage_key, 'text/markdown', 4,"
                    "  :checksum, CAST(:metadata AS jsonb))"
                ),
                {
                    "id": uuid.uuid4(),
                    "tenant_id": tenant.tenant_id,
                    "task_id": task_id,
                    "agent_id": seed.agent_id,
                    "user_id": seed.actor_user_id,
                    "logical_file_id": uuid.uuid4(),
                    "storage_key": f"tasks/{tenant.tenant_id}/{task_id}/report/v1",
                    "checksum": "sha256:" + "a" * 64,
                    "metadata": '{"kind": "DOCUMENT", "filename": "report.md"}',
                },
            )

    async with repo_session()() as session:
        bundle = await ExecutionExportRepository(session).task_bundle(tenant.tenant_id, task_id)

    assert bundle is not None
    assert bundle.sections["task.task_event"].status == "ok"
    assert bundle.sections["task.task_event"].rows
    assert bundle.sections["runtime.artifact"].status == "ok"
    assert bundle.sections["task.final_messages"].status == "ok"
    assert "route_json" not in str(bundle.sections["task.final_messages"].rows)
    assert bundle.sections["runtime.artifact"].rows


async def test_b03_reports_snapshot_metadata(tenant: TenantContext, monkeypatch: pytest.MonkeyPatch) -> None:
    """B-03: all sections read one read-only repeatable-read snapshot."""
    seed = await _run(tenant, status="COMPLETED")
    async with repo_session()() as seed_session:
        async with seed_session.begin():
            await _seed_event(seed_session, tenant, seed, seq=1, event_type="RUN_CREATED")

    async with repo_session()() as session:
        repository = ExecutionExportRepository(session)
        original = repository._read

        async def read_with_concurrent_insert(
            name: str,
            sql: sa.TextClause,
            params: Mapping[str, object],
            *,
            required: bool = False,
            row_limit: int | None = None,
        ) -> ExportSection:
            # Insert after the event section has been read but before the next section:
            # the read-only snapshot must not see this later row.
            if name == "runtime.tool_call_audit":
                async with repo_session()() as writer:
                    async with writer.begin():
                        await _seed_event(writer, tenant, seed, seq=2, event_type="RUN_FAILED")
            return await original(name, sql, params, required=required, row_limit=row_limit)

        monkeypatch.setattr(repository, "_read", read_with_concurrent_insert)
        bundle = await repository.run_bundle(tenant.tenant_id, seed.run_id)

    assert bundle is not None
    events = bundle.sections["runtime.canonical_event"]
    assert events.status == "ok"
    assert [row["seq"] for row in events.rows] == [1]
    snapshot = bundle.database_snapshot
    assert snapshot["transaction_isolation"] == "repeatable read"
    assert snapshot["transaction_read_only"] == "on"
    assert snapshot["snapshot_time"]


@pytest.mark.asyncio
async def test_e04_optional_section_failure_is_visible_not_silent(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E-04: an optional section may fail without losing the core execution facts."""
    seed = await _run(tenant, status="FAILED", error_code="RUN_NO_PROGRESS")
    async with repo_session()() as seed_session:
        async with seed_session.begin():
            await _seed_event(seed_session, tenant, seed, seq=1, event_type="RUN_CREATED")

    monkeypatch.setitem(exports._RUN_SECTION_SQL, "runtime.run_continuation", sa.text("SELECT 1 / 0"))
    async with repo_session()() as session:
        bundle = await ExecutionExportRepository(session).run_bundle(tenant.tenant_id, seed.run_id)

    assert bundle is not None
    assert bundle.sections["runtime.run_continuation"].status == "error"
    assert bundle.sections["runtime.canonical_event"].status == "ok"
    assert bundle.record["id"] == str(seed.run_id) or bundle.record["id"] == seed.run_id
    assert any(item["section"] == "runtime.run_continuation" for item in bundle.warnings)


@pytest.mark.asyncio
async def test_task_bundle_keeps_root_events_out_of_child_events(
    tenant: TenantContext,
) -> None:
    """The root task is part of the task tree, but its events belong to task.task_event."""
    seed = await _run(tenant, status="FAILED", error_code="TASK_NO_PROGRESS")
    async with repo_session()() as seed_session:
        async with seed_session.begin():
            root_id = await _seed_task(seed_session, tenant, seed, status="COMPLETED")
            await seed_session.execute(
                sa.text("UPDATE task.task_execution SET source_run_id = NULL WHERE id = :id"),
                {"id": root_id},
            )
            child_id = await seed_child_task(
                seed_session, tenant, seed, parent_id=root_id, status="COMPLETED"
            )
            for seq in (1, 2):
                await seed_task_event(
                    seed_session, tenant, task_id=root_id, seq=seq, event_type="QUEUED"
                )
            await seed_task_event(
                seed_session, tenant, task_id=child_id, seq=1, event_type="COMPLETED"
            )

    async with repo_session()() as session:
        bundle = await ExecutionExportRepository(session).task_bundle(tenant.tenant_id, root_id)

    assert bundle is not None
    report = build_report(bundle, build_diagnosis(bundle))
    assert "runtime.canonical_event" not in bundle.sections
    assert bundle.truncation == {"truncated": False}
    by_id = {item["task_id"]: item for item in report["tasks"]}
    assert len(by_id[str(root_id)]["events"]) == 2
    assert len(by_id[str(child_id)]["events"]) == 1
    assert report["summary"]["event_count"] == 2

    async with repo_session()() as session:
        repository = ExecutionExportRepository(session, ExecutionExportSettings(max_task_events=1))
        capped = await repository.task_bundle(tenant.tenant_id, root_id)
    assert capped is not None
    assert capped.truncation["omitted_task_events"] == 1
    assert "omitted_task_child_events" not in capped.truncation
    assert len(capped.sections["task.task_event.children"].rows) == 1


@pytest.mark.asyncio
async def test_run_and_task_reports_include_agent_and_actor_names(
    tenant: TenantContext,
) -> None:
    seed = await _run(tenant, status="FAILED", error_code="RUN_NO_PROGRESS")
    async with repo_session()() as seed_session:
        async with seed_session.begin():
            task_id = await _seed_task(seed_session, tenant, seed, status="FAILED")

    async with repo_session()() as session:
        repository = ExecutionExportRepository(session)
        run_bundle = await repository.run_bundle(tenant.tenant_id, seed.run_id)
        task_bundle = await repository.task_bundle(tenant.tenant_id, task_id)

    assert run_bundle is not None and task_bundle is not None
    run_report = build_report(run_bundle, build_diagnosis(run_bundle))
    task_report = build_report(task_bundle, build_diagnosis(task_bundle))
    assert run_report["execution"]["agent"]["name"] == seed.agent_name
    assert run_report["execution"]["actor"]["name"] == seed.user_name
    assert task_report["execution"]["agent"]["name"] == seed.agent_name
    assert task_report["execution"]["actor"]["name"] == seed.user_name


@pytest.mark.asyncio
async def test_task_bundle_truncation_reports_actual_omitted_and_total(
    tenant: TenantContext,
) -> None:
    seed = await _run(tenant, status="FAILED", error_code="TASK_NO_PROGRESS")
    async with repo_session()() as seed_session:
        async with seed_session.begin():
            task_id = await _seed_task(seed_session, tenant, seed, status="FAILED")
            await seed_session.execute(
                sa.text("UPDATE task.task_execution SET source_run_id = NULL WHERE id = :id"),
                {"id": task_id},
            )
            for seq in range(1, 6):
                await seed_task_event(
                    seed_session,
                    tenant,
                    task_id=task_id,
                    seq=seq,
                    event_type="TOOL_CALL",
                )

    settings = ExecutionExportSettings(max_task_events=2, max_task_children=2)
    async with repo_session()() as session:
        bundle = await ExecutionExportRepository(session, settings).task_bundle(
            tenant.tenant_id, task_id
        )

    assert bundle is not None
    assert bundle.truncation["truncated"] is True
    assert bundle.truncation["omitted_task_events"] == 3
    assert bundle.truncation["total_task_events"] == 5
    report = build_report(bundle, build_diagnosis(bundle))
    assert len(report["tasks"][0]["events"]) == 2
    assert report["summary"]["event_count"] == 2
    rendered = render_report(
        report,
        "zip",
        max_bytes=20 * 1024 * 1024,
        max_events=10_000,
    )
    assert rendered.truncated is True
    assert rendered.complete is False
    assert rendered.event_count == 2
    assert rendered.omitted_events == 3
    assert rendered.total_events == 5


async def _seed_task_source(tenant: TenantContext, count: int) -> uuid.UUID:
    seed = await _run(tenant)
    other_run = await _run(tenant)
    foreign = replace(tenant, tenant_id=f"{tenant.tenant_id}-other")
    operation = uuid.uuid4()
    async with repo_session().begin() as session:
        task = await _seed_task(session, tenant, seed, status="COMPLETED")
        await session.execute(
            sa.text(
                "UPDATE task.task_execution SET source_tool_call_id = :call, source_operation_id = :op "
                "WHERE tenant_id = :tenant AND id = :task"
            ),
            {"task": task, "tenant": tenant.tenant_id, "call": "linked", "op": operation},
        )
        linked = {"task_id": str(task)}
        for seq, (owner, run, kind, payload) in enumerate((
            (tenant, seed, "TOOL_CALL", {"task_id": str(uuid.uuid4())}),
            (tenant, seed, "ASSISTANT_DELTA", linked),
            (foreign, seed, "TOOL_CALL", linked),
            (tenant, other_run, "TOOL_CALL", linked),
            (tenant, seed, "TOOL_CALL", linked),
        ), start=1):
            await seed_event_payload(
                session, owner, run, seq=seq, event_type=kind, payload=json.dumps(payload)
            )
        await session.execute(
            sa.text(
                "UPDATE runtime.canonical_event SET is_deleted = true "
                "WHERE tenant_id = :tenant AND run_id = :run AND seq = 5"
            ),
            {"tenant": tenant.tenant_id, "run": seed.run_id},
        )
        keys = ({"tool_call_id": "linked"}, {"operation_id": str(operation)}, linked)
        for i in reversed(range(count)):
            await seed_event_payload(
                session, tenant, seed, seq=6 + i, event_type="TOOL_CALL",
                payload=json.dumps(keys[i % len(keys)]),
            )
    return task


@pytest.mark.parametrize("count", [0, 2, 3, 8])
async def test_task_source_only_probes_one_extra_matching_event(
    tenant: TenantContext, count: int,
) -> None:
    task_id = await _seed_task_source(tenant, count)
    limits: list[object] = []

    def observe_source(state: ORMExecuteState) -> None:
        if "runtime.canonical_event" in str(state.statement):
            assert isinstance(state.parameters, dict)
            limits.append(state.parameters.get("row_limit"))

    async with repo_session()() as session:
        sa.event.listen(session.sync_session, "do_orm_execute", observe_source)
        repository = ExecutionExportRepository(session, ExecutionExportSettings(max_events=2))
        bundle = await repository.task_bundle(tenant.tenant_id, task_id)

    assert bundle is not None
    assert not bundle.warnings
    assert bundle.database_snapshot["transaction_read_only"] == "on"
    assert bundle.database_snapshot["transaction_isolation"] == "repeatable read"
    assert [row["seq"] for row in bundle.sections["runtime.canonical_event"].rows] == [6, 7][:count]
    expected = {"truncated": True, "max_events": 2, "omitted_events_lower_bound": 1}
    assert bundle.truncation == (expected if count > 2 else {"truncated": False})
    assert limits == [3]  # One bounded read, no additional source COUNT.


async def _export_tree(tenant: TenantContext, *, task: bool, populated: bool) -> uuid.UUID:
    seed = await _run(tenant)
    if not task and not populated:
        return seed.run_id
    async with repo_session().begin() as session:
        root = await _seed_task(session, tenant, seed, status="COMPLETED")
        await seed_task_event(session, tenant, task_id=root, event_type="QUEUED", payload="{}")
    if populated:
        async with repo_session().begin() as session:
            child = await seed_child_task(session, tenant, seed, parent_id=root)
            await seed_task_event(session, tenant, task_id=child)
            operation = await _seed_operation(session, tenant, seed, task_id=root)
            await session.execute(
                sa.text(
                    "INSERT INTO runtime.tool_control_outbox (tenant_id,operation_id,command,not_before) "
                    "VALUES (:tenant,:operation,'SUBMIT',now())"
                ),
                {"tenant": tenant.tenant_id, "operation": operation},
            )
    return root if task else seed.run_id


@pytest.mark.parametrize("task", [False, True], ids=["run", "task"])
@pytest.mark.parametrize("case", ["empty", "populated", "truncated", "failed", "missing_id"])
async def test_dependent_reads_require_a_complete_empty_parent_to_skip(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch, task: bool, case: str,
) -> None:
    populated = case in {"populated", "truncated"}
    key = await _export_tree(tenant, task=task, populated=populated)
    if case in {"failed", "missing_id"}:
        projection = sa.text("SELECT 1 / 0" if case == "failed" else "SELECT '{}'::jsonb AS record")
        if task:
            monkeypatch.setattr(exports, "_TASK_CHILD_SQL", projection)
            monkeypatch.setattr(exports, "_TASK_OPERATION_SQL", projection)
        else:
            monkeypatch.setattr(exports, "_TASK_TREE_SQL", projection)
            monkeypatch.setitem(exports._RUN_SECTION_SQL, "runtime.tool_operation", projection)
    settings = ExecutionExportSettings(max_task_children=1 if case == "truncated" else 10)
    async with repo_session()() as session:
        repository = ExecutionExportRepository(session, settings)
        read = repository.task_bundle if task else repository.run_bundle
        with capture_sql(get_engine()) as statements:
            bundle = await read(tenant.tenant_id, key)

    assert bundle is not None
    assert bundle.database_snapshot["transaction_isolation"] == "repeatable read"
    assert bundle.database_snapshot["transaction_read_only"] == "on"
    events = "task.task_event.children" if task else "task.task_event"
    outbox = "runtime.tool_control_outbox"
    assert bundle.sections[events].status == bundle.sections[outbox].status == "ok"
    assert len(bundle.sections[outbox].rows) == int(populated)
    retained_tasks = {"populated": 2, "truncated": 1}.get(case, 0)
    assert len(bundle.sections[events].rows) == max(0, retained_tasks - int(task))
    if task:
        assert len(bundle.sections["task.task_event"].rows) == 1
    assert bundle.truncation["truncated"] == (case == "truncated")
    assert {w["section"] for w in bundle.warnings} == (
        {"task.task_execution", "runtime.tool_operation"} if case == "failed" else set()
    )
    expected = int(case != "empty")
    assert sum("FROM task.task_event" in q and "ANY(" in q for q in statements) == expected
    assert sum("FROM runtime.tool_control_outbox" in q for q in statements) == expected
    saves = len(bundle.sections) - 2 * (case == "empty") + (case == "truncated")
    assert sum(q.strip().startswith(("SELECT", "WITH")) for q in statements) == saves + 3
    assert sum(q.startswith("SAVEPOINT ") for q in statements) == saves
    assert sum(q.startswith("RELEASE SAVEPOINT ") for q in statements) == saves - len(bundle.warnings)
    assert sum(q.startswith("ROLLBACK TO SAVEPOINT ") for q in statements) == len(bundle.warnings)


def test_malformed_uuid_still_fails_validation() -> None:
    with pytest.raises(ValueError):
        exports._ids(({"id": "invalid-uuid"},), "id")
