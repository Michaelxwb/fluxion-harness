"""Draft 确认/拒绝的授权只来自受理事实：动作、消息与预览一次绑定。

真实边界：真实 PostgreSQL 的 `runtime.run_submission` / `runtime.canonical_event`。不 mock
存储；不重跑整个执行器，只验证解析器的 fail-closed 判据。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.draft_authorization import resolve_draft_action
from muad_agent_runtime.application.run_events import EventWriter
from muad_agent_runtime.infrastructure.models.runtime import RunSubmission
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.async_tool_submissions import seed_submission

pytestmark = pytest.mark.integration


@dataclass(frozen=True, slots=True)
class _Seeded:
    factory: Any
    run: Any
    submission_id: uuid.UUID
    draft_id: uuid.UUID
    draft_hash: str


async def _seed(
    engine,
    *,
    resumed: bool = False,
    include_start: bool = True,
    preview: bool = True,
    preview_before_previous: bool = False,
    second_preview: bool = False,
    persisted_text: str = "确认",
    persisted_message_id: str = "msg-current",
) -> _Seeded:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    _context, _skill, run = await seed_submission(factory)
    draft_id = uuid.uuid4()
    draft_hash = "sha256:" + "a" * 64
    submission_id = uuid.uuid4()

    async def user(session: EventWriter, message_id: str, text: str) -> int:
        return await session.append(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
            event_type="USER_MESSAGE",
            payload={"message_id": message_id, "text": text},
        )

    async def preview_event(session: EventWriter, *, run_id: uuid.UUID) -> int:
        return await session.append(
            tenant_id=run.tenant_id,
            conversation_id=run.conversation_id,
            run_id=run_id,
            event_type="ASSISTANT_MESSAGE",
            payload={"draft_id": str(draft_id), "draft_hash": draft_hash},
        )

    async with factory.begin() as session:
        writer = EventWriter(session)
        await user(writer, "msg-previous", "上一句")
        if preview_before_previous:
            await preview_event(writer, run_id=run.id)
            await user(writer, "msg-middle", "中间一句")
        elif preview:
            await preview_event(writer, run_id=uuid.uuid4())
        if second_preview:
            await preview_event(writer, run_id=uuid.uuid4())
        seq = await user(writer, persisted_message_id, persisted_text)
        session.add(
            RunSubmission(
                id=submission_id,
                tenant_id=run.tenant_id,
                actor_user_id=run.user_id,
                run_id=run.id,
                conversation_id=run.conversation_id,
                idempotency_key=uuid.uuid4().hex,
                endpoint="CREATE",
                request_fingerprint="fixture",
                first_seq=seq,
            )
        )
        if include_start:
            await writer.append(
                tenant_id=run.tenant_id,
                conversation_id=run.conversation_id,
                run_id=run.id,
                submission_id=submission_id,
                event_type="RUN_CREATED",
                payload={"conversation_id": str(run.conversation_id), "resumed": resumed},
            )
    return _Seeded(factory, run, submission_id, draft_id, draft_hash)


async def _resolve(
    seeded: _Seeded,
    *,
    text: str = "确认",
    message_id: str = "msg-current",
    submission_id: uuid.UUID | None = None,
):
    return await resolve_draft_action(
        lambda: seeded.factory,
        tenant_id=seeded.run.tenant_id,
        conversation_id=seeded.run.conversation_id,
        run_id=seeded.run.id,
        submission_id=seeded.submission_id if submission_id is None else submission_id,
        input_text=text,
        input_message_id=message_id,
    )


async def test_fresh_submission_binds_the_immediate_preview(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)

    authorization = await _resolve(seeded)

    assert authorization is not None
    assert authorization.action == "CONFIRM"
    assert authorization.draft_id == seeded.draft_id
    assert authorization.draft_hash == seeded.draft_hash
    assert authorization.confirmation_ref == "msg-current"
    assert authorization.preview_seq > 0


async def test_reject_text_binds_the_same_preview(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, persisted_text="拒绝")

    authorization = await _resolve(seeded, text="拒绝")

    assert authorization is not None and authorization.action == "REJECT"
    assert authorization.draft_id == seeded.draft_id


async def test_resumed_submission_never_authorizes(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, resumed=True)

    assert await _resolve(seeded) is None


async def test_missing_run_created_fails_closed(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, include_start=False)

    assert await _resolve(seeded) is None


async def test_missing_preview_is_not_authorized(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, preview=False)

    assert await _resolve(seeded) is None


async def test_preview_before_the_previous_user_message_is_not_bound(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, preview_before_previous=True)

    assert await _resolve(seeded) is None


async def test_latest_preview_in_the_window_is_bound(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, second_preview=True)

    authorization = await _resolve(seeded)

    assert authorization is not None
    # 第二条预览仍是同一份 draft 数据；解析器选窗口内 seq 最大的一条。
    assert authorization.draft_id == seeded.draft_id


async def test_preview_from_the_current_run_is_not_bound(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)
    # 把窗口内预览改写成“当前 Run 自己写的”，授权必须拒绝。
    async with seeded.factory.begin() as session:
        await session.execute(
            sa.text(
                "UPDATE runtime.canonical_event SET run_id=:run WHERE tenant_id=:tenant"
                " AND conversation_id=:conversation AND event_type='ASSISTANT_MESSAGE'"
                " AND payload_json ? 'draft_id'"
            ),
            {
                "run": seeded.run.id,
                "tenant": seeded.run.tenant_id,
                "conversation": seeded.run.conversation_id,
            },
        )

    assert await _resolve(seeded) is None


async def test_persisted_text_must_match_the_admitted_message(async_tool_database) -> None:
    seeded = await _seed(async_tool_database, persisted_text="可以")

    assert await _resolve(seeded, text="确认") is None


async def test_message_id_must_match_the_admitted_message(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)

    assert await _resolve(seeded, message_id="msg-other") is None


async def test_missing_submission_fails_closed(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)

    assert await _resolve(seeded, submission_id=uuid.uuid4()) is None


async def test_non_confirm_text_is_not_an_action(async_tool_database) -> None:
    seeded = await _seed(async_tool_database)

    assert await _resolve(seeded, text="你好") is None
