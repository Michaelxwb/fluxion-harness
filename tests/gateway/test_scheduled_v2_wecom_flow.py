"""TASK-025 · WeCom 用户确认（S-01、S-06、E-08、E-09）。

真实边界：真实 `InboundPipeline`（生产命令/回复链路、去重占位与受理裁决、`RunRequest` 组装）
+ 真实契约。Worker Draft 读面用结构替身：断言 hash 由**服务端**读出、surface/ref 来自真实
入站消息，同一条消息重投用同一个幂等键。

覆盖：确认成功/重放/未绑定/无权限/坏 id；普通文本只进聊天 Run，不再做 Human 回答分流。
"""

from __future__ import annotations

import uuid
from typing import Any
from uuid import UUID

import pytest
from fakes import FakeConsoleClient, FakeRuntimeClient, make_envelope, resolved_response
from muad_api import AppError
from muad_api.catalog import MessageCatalog
from muad_api.error_codes import ErrorCode
from muad_contracts import ConfirmationSurface
from muad_im_gateway.application.inbound import InboundPipeline
from muad_im_gateway.application.inbound_schedules import ChatScheduleService
from muad_im_gateway.application.runtime_client import SseEvent
from muad_im_gateway.channels.fake import FakeChannelAdapter
from muad_im_gateway.infrastructure.dedupe import (
    InMemoryDedupeStore,
    NullDedupeStore,
)

pytestmark = pytest.mark.integration

TENANT = "tenant-sched025"
DRAFT_ID = UUID("40000000-0000-4000-8000-000000000001")
DRAFT_HASH = "sha256:" + "a" * 64
NEXT_FIRE_AT = "2026-11-18T01:00:00+00:00"
COMPLETED_STREAM = [
    SseEvent(type="run.created", data={"run_id": "run-1", "resumed": False}),
    SseEvent(type="message.delta", data={"delta": "好的"}),
    SseEvent(type="run.completed", data={"status": "COMPLETED", "final_text": "好的"}),
]


class FakeScheduleOwner:
    """Worker 的 Draft 读面 + 确认动作：记录每一次调用，可按用例注入失败。"""

    def __init__(self) -> None:
        self.drafts: dict[UUID, dict[str, Any]] = {}
        self.get_calls: list[dict[str, Any]] = []
        self.confirm_calls: list[dict[str, Any]] = []
        self.get_error: AppError | None = None
        self.confirm_error: AppError | None = None
        self.confirm_response: dict[str, Any] = {
            "schedule_id": str(uuid.uuid4()),
            "status": "ACTIVE",
            "revision_no": 1,
            "config_version": 1,
            "next_fire_at": NEXT_FIRE_AT,
        }

    async def get_schedule_draft(self, **kwargs: Any) -> dict[str, Any]:
        self.get_calls.append(kwargs)
        if self.get_error is not None:
            raise self.get_error
        draft = self.drafts.get(kwargs["draft_id"])
        if draft is None:
            raise AppError(ErrorCode.SCHEDULE_NOT_FOUND)
        return draft

    async def confirm_draft(self, **kwargs: Any) -> dict[str, Any]:
        self.confirm_calls.append(kwargs)
        if self.confirm_error is not None:
            raise self.confirm_error
        return self.confirm_response


def _pipeline(
    console: FakeConsoleClient,
    runtime: FakeRuntimeClient,
    *,
    catalog: MessageCatalog,
    owner: FakeScheduleOwner | None = None,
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
        schedules=ChatScheduleService(
            owner=owner or FakeScheduleOwner(),
            tenant_id=TENANT,
        ),
    )


def _sent_texts(adapter: FakeChannelAdapter) -> list[str]:
    return [message.text for _route, message in adapter.sent]


def _draft() -> dict[str, Any]:
    return {
        "draft_id": str(DRAFT_ID),
        "draft_hash": DRAFT_HASH,
        "status": "PENDING",
        "preview": {
            "mode": "REMINDER",
            "payload": {"kind": "REMINDER", "text": "每天 9 点提醒"},
            "session_target": "isolated",
            "what": "每天 9 点提醒",
            "when": "CRON 0 1 * * * (Asia/Shanghai)",
            "first_fire_at": NEXT_FIRE_AT,
            "delivery": "PUSH",
            "tools_allow": [],
            "budget_source": "NONE",
        },
        "expires_at": "2026-11-15T13:00:00+00:00",
    }


# ---------------------------------------------------------------- Draft 确认


async def test_confirm_command_uses_the_server_side_hash_and_inbound_reference(
    catalog: MessageCatalog,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(COMPLETED_STREAM)
    owner, adapter = FakeScheduleOwner(), FakeChannelAdapter()
    owner.drafts[DRAFT_ID] = _draft()
    pipeline = _pipeline(console, runtime, catalog=catalog, owner=owner)

    accepted = await pipeline.handle(adapter, make_envelope(f"/confirm {DRAFT_ID}"))

    assert accepted is True
    assert runtime.run_requests == []
    assert owner.get_calls == [
        {
            "tenant_id": TENANT,
            "user_id": console.resolve_response.platform_user_id,
            "agent_id": console.resolve_response.agent_id,
            "draft_id": DRAFT_ID,
        }
    ]
    confirm = owner.confirm_calls[0]
    # hash 只来自服务端读到的 Draft；用户给的只有 id。
    assert confirm["payload"] == {"draft_hash": DRAFT_HASH}
    assert confirm["surface"] == ConfirmationSurface.WECOM
    # 一次用户动作 = 一个稳定引用 = 同一条入站消息（重投不重复生效）。
    assert confirm["ref"] == "msg-1"
    assert confirm["idempotency_key"] == "msg-1"
    assert _sent_texts(adapter) == [f"已确认，定时任务首次触发：{NEXT_FIRE_AT}"]


async def test_replayed_confirm_reuses_the_same_key_and_never_creates_a_run(
    catalog: MessageCatalog,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(COMPLETED_STREAM)
    owner, adapter = FakeScheduleOwner(), FakeChannelAdapter()
    owner.drafts[DRAFT_ID] = _draft()
    # 模拟去重窗口之后平台重投同一条消息：确认必须还是同一个幂等身份。
    pipeline = _pipeline(
        console, runtime, catalog=catalog, owner=owner, dedupe=NullDedupeStore()
    )
    envelope = make_envelope(f"/confirm {DRAFT_ID}")

    await pipeline.handle(adapter, envelope)
    await pipeline.handle(adapter, envelope)

    assert [call["idempotency_key"] for call in owner.confirm_calls] == ["msg-1", "msg-1"]
    assert [call["ref"] for call in owner.confirm_calls] == ["msg-1", "msg-1"]
    assert runtime.run_requests == []


async def test_confirm_requires_a_bound_and_authorized_user(catalog: MessageCatalog) -> None:
    owner = FakeScheduleOwner()
    owner.drafts[DRAFT_ID] = _draft()
    console = FakeConsoleClient()
    console.resolve_response = resolved_response(bound=False)
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(
        console, FakeRuntimeClient(COMPLETED_STREAM), catalog=catalog, owner=owner
    )

    await pipeline.handle(adapter, make_envelope(f"/confirm {DRAFT_ID}"))

    assert _sent_texts(adapter) == ["请先使用 /bind <绑定码> 完成身份绑定"]
    assert owner.get_calls == []

    console.resolve_response = resolved_response(authorized=False)
    await pipeline.handle(adapter, make_envelope(f"/confirm {DRAFT_ID}", message_id="msg-2"))

    assert _sent_texts(adapter) == ["请先使用 /bind <绑定码> 完成身份绑定", "当前账号未获得该智能体使用权限"]
    assert owner.get_calls == []


async def test_confirm_rejects_a_malformed_draft_id(catalog: MessageCatalog) -> None:
    owner = FakeScheduleOwner()
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    adapter = FakeChannelAdapter()
    pipeline = _pipeline(
        console, FakeRuntimeClient(COMPLETED_STREAM), catalog=catalog, owner=owner
    )

    accepted = await pipeline.handle(adapter, make_envelope("/confirm not-a-uuid"))

    assert accepted is True
    assert _sent_texts(adapter) == ["用法：/confirm <草稿编号>"]
    assert owner.get_calls == []


async def test_confirm_failure_is_reported_and_not_treated_as_accepted(
    catalog: MessageCatalog,
) -> None:
    console = FakeConsoleClient()
    console.resolve_response = resolved_response()
    runtime = FakeRuntimeClient(COMPLETED_STREAM)
    owner, adapter = FakeScheduleOwner(), FakeChannelAdapter()
    owner.drafts[DRAFT_ID] = _draft()
    owner.confirm_error = AppError(ErrorCode.SCHEDULE_DRAFT_EXPIRED)
    pipeline = _pipeline(console, runtime, catalog=catalog, owner=owner)

    accepted = await pipeline.handle(adapter, make_envelope(f"/confirm {DRAFT_ID}"))

    # 未受理 ⇒ 平台可重投；确认本身幂等，重试不会重复生效。
    assert accepted is False
    assert runtime.run_requests == []
    assert len(_sent_texts(adapter)) == 1
    assert _sent_texts(adapter)[0] != "用法：/confirm <草稿编号>"
