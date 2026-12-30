import io
from datetime import UTC, datetime, timedelta

from httpx import ASGITransport, AsyncClient
from muad_agent_runtime.infrastructure.models.runtime import RunRecord
from muad_console_platform.infrastructure.db import get_session_factory
from muad_console_platform.main import app
from muad_contracts.attachments import XLSX_MEDIA_TYPE
from openpyxl import load_workbook
from sqlalchemy import update

from console_internal.conftest import TenantContext
from tests.console_platform.execution_export_fixtures import _run, seed_event_payload
from tests.internal_service import internal_service_token, service_headers  # noqa: F401

URL = "/internal/runtime/usage/export"
WINDOW = {
    "start": "2026-10-11T18:00:00",
    "end": "2026-10-11T19:00:00",
    "timezone": "Asia/Shanghai",
}


async def test_usage_export_requires_service_identity(tenant: TenantContext) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(URL, params=WINDOW, headers={"X-Tenant-Id": tenant.tenant_id})
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


async def test_usage_export_workbook_scopes_the_window_and_message_to_the_run(tenant: TenantContext) -> None:
    included = await _run(tenant)
    boundary = await _run(tenant)
    start = datetime(2026, 10, 11, 10, tzinfo=UTC)
    async with get_session_factory()() as session, session.begin():
        for seed, created in ((included, start), (boundary, start + timedelta(hours=1))):
            statement = update(RunRecord).where(RunRecord.id == seed.run_id).values(create_time=created)
            await session.execute(statement)
        await seed_event_payload(
            session, tenant, included, seq=1, event_type="USER_MESSAGE", payload='{"text":"核对这周用量"}',
        )
        await seed_event_payload(
            session, tenant, included, seq=2, event_type="ASSISTANT_MESSAGE", payload='{"text":"助手回复"}',
        )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(URL, params=WINDOW, headers=service_headers(tenant.tenant_id))
        other = await client.get(URL, params=WINDOW, headers=service_headers(tenant.other_tenant_id))

    assert response.status_code == 200
    assert response.headers["content-type"] == XLSX_MEDIA_TYPE
    assert response.headers["cache-control"] == "no-store"
    book = load_workbook(io.BytesIO(response.content), read_only=True)
    try:
        assert book.sheetnames == ["用量汇总", "按日统计", "运行明细"]
        summary = dict(book["用量汇总"].iter_rows(min_row=2, max_col=2, values_only=True))
        assert summary["请求次数"] == 1
        headers, exported = list(book["运行明细"].values)
        assert headers[:3] == ("Run ID", "Trace ID", "用户消息")
        assert exported[:3] == (str(included.run_id), included.trace_id, "核对这周用量")
    finally:
        book.close()
    assert other.status_code == 200
    other_book = load_workbook(io.BytesIO(other.content), read_only=True)
    try:
        assert len(list(other_book["运行明细"].values)) == 1
    finally:
        other_book.close()
