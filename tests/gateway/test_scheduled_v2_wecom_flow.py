"""TASK-025 / TASK-006 · WeCom 的 Draft 确认已经是普通文本（S-01、S-06、E-08、E-09）。

真实边界：真实 `InboundPipeline`（生产消息链路、去重占位与受理裁决、`RunRequest` 组装）+
真实契约。Gateway 不再解析 `/confirm <draft_id>`，也不再代理 Worker 的确认接口；用户回复
「确认」/「拒绝」与任何普通消息一样进入聊天 Run，由 Runtime 的受门禁工具执行。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fakes import FakeConsoleClient, FakeRuntimeClient, resolved_response
from muad_api.catalog import MessageCatalog
from muad_contracts import InboundEvent
from muad_im_gateway.application import inbound as inbound_module
from muad_im_gateway.application.inbound import InboundPipeline
from muad_im_gateway.application.inbound_streams import _envelope
from muad_im_gateway.application.runtime_client import SseEvent
from muad_im_gateway.channels.fake import FakeChannelAdapter
from muad_im_gateway.infrastructure.dedupe import InMemoryDedupeStore

pytestmark = pytest.mark.integration

TENANT = "tenant-sched025"
DRAFT_ID = UUID("40000000-0000-4000-8000-000000000001")
COMPLETED_STREAM = [
    SseEvent(type="run.created", data={"run_id": "run-1", "resumed": False}),
    SseEvent(type="message.delta", data={"delta": "好的"}),
    SseEvent(type="run.completed", data={"status": "COMPLETED", "final_text": "好的"}),
]


def _pipeline(
    console: FakeConsoleClient,
    runtime: FakeRuntimeClient,
    *,
    catalog: MessageCatalog,
    dedupe: Any = None,
) -> InboundPipeline:
    return InboundPipeline(
        dedupe=dedupe if dedupe is not None else InMemoryDedupeStore(),
        console=console,
        runtime=runtime,
        catalog=catalog,
        tenant_id=TENANT,
        runtime_reconnect_attempts=0,
        runtime_reconnect_delay_sec=0.0,
    )


@pytest.mark.parametrize(
    "text",
    ["确认", "拒绝", f"/confirm {DRAFT_ID}"],
)
async def test_confirm_text_is_routed_as_a_normal_run_message(
    catalog: MessageCatalog, text: str
) -> None:
    """确认词与旧的 `/confirm <id>` 都不再有命令分支：原样作为用户消息进入 Run。"""
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(COMPLETED_STREAM)
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(console, runtime, catalog=catalog)

    received_at = datetime(2026, 1, 1, tzinfo=UTC)
    event = InboundEvent(
        event_id=uuid4(), channel="WECOM", tenant_id=TENANT, bot_id="bot-1",
        external_message_id="msg-1", external_user_id="user-1", text=text, received_at=received_at,
    )
    accepted = await pipeline.handle_stream_event(adapter, _envelope(event, adapter))

    assert accepted is True
    assert len(runtime.run_requests) == 1
    assert runtime.run_requests[0].message.text == text
    assert runtime.run_requests[0].message.received_at == received_at
    assert not hasattr(inbound_module, "SCHEDULE_CONFIRM_COMMAND")
    assert not hasattr(inbound_module, "ChatScheduleService")
