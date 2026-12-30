from __future__ import annotations

import json
import uuid

import httpx
import pytest
from muad_agent_runtime.infrastructure.console_client import (
    EXPORT_TIMEOUT_SEC,
    ConsoleExecutionExportClient,
)
from muad_agent_tools.ports import PortError
from muad_api import AppError


async def test_export_run_sends_identity_and_parses_headers() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["timeout"] = request.extensions.get("timeout")
        return httpx.Response(
            200,
            content=b"zip-bytes",
            headers={
                "Content-Type": "application/zip",
                "X-Export-Filename": "run-1-failed.zip",
                "X-Export-Truncated": "false",
                "X-Export-Complete": "true",
                "X-Export-Event-Count": "7",
                "X-Export-Omitted-Events": "2",
                "X-Export-Total-Events": "9",
            },
        )

    client = ConsoleExecutionExportClient(
        "http://console",
        service_token="svc",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://console"),
    )
    result = await client.export_run(
        tenant_id="tenant",
        run_id=uuid.uuid4(),
        store_format="zip",
        locale="zh-CN",
        trace_id="trace",
    )

    assert result.content == b"zip-bytes"
    assert result.filename == "run-1-failed.zip"
    assert result.event_count == 7
    assert result.omitted_events == 2
    assert result.total_events == 9
    headers = captured["headers"]
    assert headers["x-internal-service"] == "svc"
    assert headers["x-tenant-id"] == "tenant"
    assert headers["x-locale"] == "zh-CN"
    assert headers["x-trace-id"] == "trace"
    assert "format=zip" in str(captured["url"])
    assert captured["timeout"]["read"] == EXPORT_TIMEOUT_SEC


async def test_export_task_uses_task_path() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(
            200,
            content=b"zip",
            headers={
                "Content-Type": "application/zip",
                "X-Export-Filename": "task-1.zip",
                "X-Export-Truncated": "false",
                "X-Export-Complete": "true",
                "X-Export-Event-Count": "1",
                "X-Export-Omitted-Events": "unknown",
                "X-Export-Total-Events": "unknown",
            },
        )

    client = ConsoleExecutionExportClient(
        "http://console",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://console"),
    )
    result = await client.export_task(
        tenant_id="tenant",
        task_id=uuid.uuid4(),
        store_format="json",
        locale="en-US",
    )

    assert "/internal/runtime/tasks/" in captured["url"]
    assert "format=json" in captured["url"]
    assert result.omitted_events is None and result.total_events is None


async def test_export_maps_console_error_envelope() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            content=json.dumps({"code": "COMMON_NOT_FOUND", "msg": "not found"}).encode(),
            headers={"Content-Type": "application/json"},
        )

    client = ConsoleExecutionExportClient(
        "http://console",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://console"),
    )
    with pytest.raises(AppError) as caught:
        await client.export_run(
            tenant_id="tenant",
            run_id=uuid.uuid4(),
            store_format="zip",
            locale="zh-CN",
        )

    assert caught.value.code == "COMMON_NOT_FOUND"


@pytest.mark.parametrize(
    ("body", "code", "message"),
    [
        (b'{"code":"ATTACHMENT_TOO_LARGE"}', "ATTACHMENT_TOO_LARGE", "Shorten the date range"),
        (b'{"error":{"code":"COMMON_FORBIDDEN"}}', "COMMON_FORBIDDEN", "Unable to export"),
        (b"bad gateway", "COMMON_INTERNAL_ERROR", "Unable to export"),
    ],
)
async def test_export_usage_maps_console_errors(body: bytes, code: str, message: str) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(400, content=body))
    async with httpx.AsyncClient(transport=transport) as http:
        client = ConsoleExecutionExportClient("http://console", client=http)
        with pytest.raises(PortError, match=message) as caught:
            await client.export_usage(
                tenant_id="tenant", start="2026-12-01", end="2026-12-30",
                timezone="UTC", trace_id="trace",
            )
    assert caught.value.code == code


async def test_export_requires_filename_header() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"zip")

    client = ConsoleExecutionExportClient(
        "http://console",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://console"),
    )
    with pytest.raises(AppError):
        await client.export_run(
            tenant_id="tenant",
            run_id=uuid.uuid4(),
            store_format="zip",
            locale="zh-CN",
        )
