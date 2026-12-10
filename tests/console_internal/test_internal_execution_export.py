"""Internal Runtime -> Console execution export endpoints."""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from httpx import ASGITransport, AsyncClient
from muad_console_platform.application.execution_export_settings import ExecutionExportSettings
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.main import app
from sqlalchemy import text

from console_internal.conftest import TenantContext
from tests.console_platform.execution_export_fixtures import (
    RunSeed,
    _run,
    repo_session,
    seed_event_payload,
)
from tests.console_platform.test_execution_export_api import _seed_failed_run
from tests.internal_service import internal_service_token, service_headers  # noqa: F401


@pytest.fixture
async def cleanup_runtime_rows(tenant: TenantContext) -> None:
    yield
    statements = (
        "task.task_event",
        "task.task_delivery_attempt",
        "task.task_delivery",
        "task.message_outbox",
        "task.task_human_interaction",
        "task.task_execution_checkpoint",
        "task.task_execution",
        "runtime.tool_control_outbox",
        "runtime.tool_result_inbox",
        "runtime.run_continuation",
        "runtime.tool_operation",
        "runtime.canonical_event",
        "runtime.run_interrupt",
        "runtime.runtime_snapshot",
        "runtime.artifact",
        "runtime.run_record",
        "runtime.conversation",
    )
    async with get_session_factory()() as session:
        for table in statements:
            await session.execute(
                text(f"DELETE FROM {table} WHERE tenant_id LIKE :tenant_prefix"),
                {"tenant_prefix": f"{tenant.tenant_id}%"},
            )
        await session.commit()


pytestmark = pytest.mark.usefixtures("cleanup_runtime_rows")


def _anonymous_client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_internal_run_export_requires_service_identity(tenant: TenantContext) -> None:
    run_id, _ = await _seed_failed_run(tenant)
    async with _anonymous_client() as client:
        response = await client.get(
            f"/internal/runtime/runs/{run_id}/export",
            headers={"X-Tenant-Id": tenant.tenant_id},
        )
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


async def test_internal_run_export_without_admin_session(tenant: TenantContext) -> None:
    run_id, _ = await _seed_failed_run(tenant)
    async with _anonymous_client() as client:
        response = await client.get(
            f"/internal/runtime/runs/{run_id}/export",
            headers=service_headers(tenant.tenant_id),
        )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["x-export-filename"].endswith(".zip")
    assert response.headers["x-export-truncated"] in {"true", "false"}
    assert response.headers["x-export-complete"] in {"true", "false"}
    assert int(response.headers["x-export-event-count"]) >= 1
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert "report.json" in archive.namelist()


async def _seed_events(tenant: TenantContext, count: int) -> RunSeed:
    seed = await _run(tenant, status="FAILED", error_code="RUN_NO_PROGRESS")
    async with repo_session()() as session:
        async with session.begin():
            for seq in range(1, count + 1):
                await seed_event_payload(
                    session,
                    tenant,
                    seed,
                    seq=seq,
                    event_type="RUN_STAGE",
                    payload='{"status": "RUNNING"}',
                )
    return seed


async def test_internal_run_export_does_not_truncate_within_budget(
    tenant: TenantContext,
) -> None:
    seed = await _seed_events(tenant, 120)

    async with _anonymous_client() as client:
        response = await client.get(
            f"/internal/runtime/runs/{seed.run_id}/export",
            headers=service_headers(tenant.tenant_id),
        )

    assert response.status_code == 200, response.text
    assert response.headers["x-export-truncated"] == "false"
    assert response.headers["x-export-complete"] == "true"
    assert response.headers["x-export-event-count"] == "120"
    assert response.headers["x-export-omitted-events"] == "0"
    assert response.headers["x-export-total-events"] == "120"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        report = json.loads(archive.read("report.json"))
    assert report["truncation"]["truncated"] is False
    assert report["data_quality"]["complete"] is True
    assert len(report["timeline"]) == 120


async def test_internal_run_export_truncation_flags_match_package(
    tenant: TenantContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ExecutionExportSettings,
        "from_shared",
        classmethod(lambda cls, settings=None: ExecutionExportSettings(max_events=40)),
    )
    seed = await _seed_events(tenant, 120)

    async with _anonymous_client() as client:
        response = await client.get(
            f"/internal/runtime/runs/{seed.run_id}/export",
            headers=service_headers(tenant.tenant_id),
        )

    assert response.status_code == 200, response.text
    assert response.headers["x-export-truncated"] == "true"
    assert response.headers["x-export-complete"] == "false"
    assert response.headers["x-export-event-count"] == "40"
    assert response.headers["x-export-omitted-events"] == "80"
    assert response.headers["x-export-total-events"] == "120"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        report = json.loads(archive.read("report.json"))
    assert report["truncation"]["truncated"] is True
    assert report["truncation"]["omitted_events"] == 80
    assert report["truncation"]["total_events"] == 120
    assert report["data_quality"]["complete"] is False
    assert int(response.headers["x-export-event-count"]) == len(report["timeline"])


async def test_internal_task_export_without_admin_session(tenant: TenantContext) -> None:
    _, task_id = await _seed_failed_run(tenant)
    async with _anonymous_client() as client:
        response = await client.get(
            f"/internal/runtime/tasks/{task_id}/export",
            headers=service_headers(tenant.tenant_id),
        )
    assert response.status_code == 200, response.text
    assert response.headers["x-export-filename"].startswith("task-")
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert "report.json" in archive.namelist()


async def test_internal_export_is_tenant_scoped(tenant: TenantContext) -> None:
    run_id, _ = await _seed_failed_run(tenant)
    async with _anonymous_client() as client:
        response = await client.get(
            f"/internal/runtime/runs/{run_id}/export",
            headers=service_headers(tenant.other_tenant_id),
        )
    assert response.status_code == 404
    assert response.json()["code"] == "COMMON_NOT_FOUND"


async def test_internal_export_rejects_invalid_format(tenant: TenantContext) -> None:
    run_id, _ = await _seed_failed_run(tenant)
    async with _anonymous_client() as client:
        response = await client.get(
            f"/internal/runtime/runs/{run_id}/export?format=xml",
            headers=service_headers(tenant.tenant_id),
        )
    assert response.status_code == 422
    assert response.json()["code"] == "COMMON_VALIDATION_ERROR"
