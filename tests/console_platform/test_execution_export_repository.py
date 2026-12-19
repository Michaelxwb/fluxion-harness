"""Execution-export repository: full chain, task tree, snapshot and section degradation.

Covers B-01 / B-02 / B-03 / E-04 against real PostgreSQL. The repository must own the
first statement of the request so the repeatable-read snapshot is established before
any section is read.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from muad_console_platform.application.execution_diagnosis import build_diagnosis
from muad_console_platform.application.execution_export_render import render_report
from muad_console_platform.application.execution_export_settings import ExecutionExportSettings
from muad_console_platform.application.execution_export_view import build_report
from muad_console_platform.infrastructure.repositories.execution_export_repository import (
    ExecutionExportRepository,
    ExportSection,
)

from console_platform.conftest import TenantContext
from tests.console_platform.execution_export_fixtures import (
    _run,
    _seed_event,
    _seed_task,
    cleanup_execution_export_rows,  # noqa: F401
    repo_session,
    seed_child_task,
    seed_task_event,
)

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

    async with repo_session()() as session:
        bundle = await ExecutionExportRepository(session).run_bundle(tenant.tenant_id, seed.run_id)

    assert bundle is not None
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
            sql: str,
            params: dict[str, Any],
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

    async with repo_session()() as session:
        repository = ExecutionExportRepository(session)
        original = repository._read

        async def flaky_read(
            name: str,
            sql: str,
            params: dict[str, Any],
            *,
            required: bool = False,
            row_limit: int | None = None,
        ) -> ExportSection:
            if name == "runtime.run_continuation":
                return ExportSection(status="error", error_code="InjectedFailure")
            return await original(name, sql, params, required=required, row_limit=row_limit)

        monkeypatch.setattr(repository, "_read", flaky_read)
        bundle = await repository.run_bundle(tenant.tenant_id, seed.run_id)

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
    by_id = {item["task_id"]: item for item in report["tasks"]}
    assert len(by_id[str(root_id)]["events"]) == 2
    assert len(by_id[str(child_id)]["events"]) == 1
    assert report["summary"]["event_count"] == 2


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
