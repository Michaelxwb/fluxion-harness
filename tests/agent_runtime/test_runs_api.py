import asyncio
import json
import re
import uuid
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from httpx import AsyncClient, Response
from muad_agent_core.adjudication.settings import AdjudicationSettings
from muad_agent_runtime.application.attachments.workspace_inputs import WorkspaceInputPolicy
from muad_agent_runtime.application.channel_conversations import ConversationScope
from muad_agent_runtime.application.executor import ExecutionDefaults, ExecutorRequest
from muad_agent_runtime.application.run_service import RunService, snapshot_policy
from muad_agent_runtime.application.run_submission import RunSubmissionService
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.async_tools import RunContinuation, ToolOperation
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    ChannelConversation,
    ChannelNotification,
    Conversation,
    RunAdmissionCounter,
    RunInterrupt,
    RunRecord,
    RunSubmission,
    RuntimeSnapshot,
)
from muad_agent_runtime.infrastructure.runtime_snapshot_store import (
    RuntimeSnapshotStore,
    snapshot_content_hash,
    snapshot_content_values,
)
from muad_agent_runtime.main import app
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import CompletionMode, OperationStatus, ResolveDefinitionResponse
from muad_contracts.egress_budget import EffectiveEgressBudget
from muad_contracts.platform_settings import LearningSettings
from muad_contracts.webchat import (
    ADMISSION_CONVERSATION_ID_HEADER,
    ADMISSION_EXECUTION_STATUS_HEADER,
    ADMISSION_RESUMED_HEADER,
    ADMISSION_RUN_ID_HEADER,
    ADMISSION_RUN_STATUS_HEADER,
)
from sqlalchemy import event, select

from agent_runtime import test_capacity_webchat_upload_runtime_api as uploads
from agent_runtime.conftest import FakeExecutor, FakeResolveClient, TenantContext, parse_sse
from agent_runtime.http_server import serve_bound
from tests.internal_service import service_headers
from tests.stop_command import stop_command, stop_request

ENTRY_ID = uuid.uuid4()


def _headers(tenant: TenantContext) -> dict[str, str]:
    return {"X-Tenant-Id": tenant.tenant_id}


def _payload(tenant: TenantContext, text: str = "hello runtime") -> dict[str, Any]:
    return {
        "agent_id": str(tenant.agent_id),
        "platform_user_id": str(tenant.platform_user_id),
        "channel": {
            "type": "WECOM",
            "entry_id": str(ENTRY_ID),
            "bot_id": "bot-1",
            "external_conversation_id": "ext-1",
        },
        "message": {"id": f"msg-{uuid.uuid4()}", "type": "text", "text": text},
    }


def _attachment_ref(storage_key: str) -> dict[str, Any]:
    """入站附件引用（形状来自 contracts；`kind=DOCUMENT` 不触发内联读盘）。"""
    return {
        "storage_key": storage_key,
        "kind": "DOCUMENT",
        "media_type": "text/plain",
        "size": 12,
        "filename": "note.txt",
        "checksum": "sha256:" + "b" * 64,
        "source_channel": "WECOM",
    }


def _expected_policy() -> dict[str, object]:
    # 真实创建路径还冻结成员事实（该租户的模型没有成员）；bwrap 模式下的新建路径
    # 会默认冻结工作区附件输入策略（见 RunService._create_run 的 sandbox_mode 分支）。
    return {
        **snapshot_policy(
            execution=ExecutionDefaults(workspace_inputs=WorkspaceInputPolicy()),
            members=(),
            adjudication=AdjudicationSettings.from_env(),
        ),
        "learning": asdict(LearningSettings()),
        "egress_budget": EffectiveEgressBudget().model_dump(mode="json"),
    }


def _expected_hash(resolved: ResolveDefinitionResponse) -> str:
    return snapshot_content_hash(
        {
            "schema_version": 1,
            "agent_revision": resolved.agent.revision,
            "model_revision": resolved.model.revision,
            "agent_json": resolved.agent.model_dump(mode="json"),
            "model_json": {
                k: v for k, v in resolved.model.model_dump(mode="json").items() if k != "api_key"
            },
            "skill_catalog_json": [skill.model_dump(mode="json") for skill in resolved.skills],
            "mcp_catalog_json": [server.model_dump(mode="json") for server in resolved.mcp_servers],
            "policy_json": _expected_policy(),
            "prompt_template_version": "1",
        }
    )


async def _insert_run(
    tenant: TenantContext,
    status: str,
    *,
    lease_until: datetime | None = None,
    with_interrupt: bool = False,
    human_options: list[dict[str, str]] | None = None,
    resolved: ResolveDefinitionResponse | None = None,
    entry_id: uuid.UUID = ENTRY_ID,
) -> tuple[uuid.UUID, uuid.UUID]:
    session_factory = get_session_factory()
    async with session_factory() as session:
        conversation = Conversation(
            tenant_id=tenant.tenant_id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status="ACTIVE",
            last_seq=0,
            channel_account_id=entry_id,
            external_thread_id="ext-1",
        )
        session.add(conversation)
        await session.flush()
        run = RunRecord(
            tenant_id=tenant.tenant_id,
            conversation_id=conversation.id,
            user_id=tenant.platform_user_id,
            agent_id=tenant.agent_id,
            status=status,
            input_text="pending input",
            # 生产 Run 行总有受理时间：续跑的受理回执要把状态投影回给调用方（TASK-010）。
            start_time=datetime.now(UTC),
            deadline_at=datetime.now(UTC) + timedelta(minutes=2),
            trace_id=uuid.uuid4().hex,
            cancel_requested=False,
            lease_until=lease_until,
        )
        session.add(run)
        await session.flush()
        if resolved is not None:
            snapshot = RuntimeSnapshot(
                tenant_id=tenant.tenant_id,
                schema_version=1,
                agent_revision=resolved.agent.revision,
                model_revision=resolved.model.revision,
                agent_json=resolved.agent.model_dump(mode="json"),
                model_json=resolved.model.model_dump(mode="json"),
                skill_catalog_json=[skill.model_dump(mode="json") for skill in resolved.skills],
                mcp_catalog_json=[server.model_dump(mode="json") for server in resolved.mcp_servers],
                # 执行期策略按生产口径冻结：resume 路径要求 `memory` 分组叶子完整
                # （`run_service._frozen_memory_policy`），手写残缺快照会被拒。
                policy_json=snapshot_policy(),
                prompt_template_version="1",
                content_hash="",
            )
            snapshot.content_hash = snapshot_content_hash(snapshot_content_values(snapshot))
            shared = await RuntimeSnapshotStore(session).insert_shared(snapshot)
            await session.flush()
            run.snapshot_id = shared.id
        if with_interrupt:
            session.add(
                RunInterrupt(
                    tenant_id=tenant.tenant_id,
                    run_id=run.id,
                    conversation_id=conversation.id,
                    # 应用只写 HUMAN_INPUT / MEMORY_CONFIRMATION；旧 `CONFIRM` 夹具已不再出现。
                    interrupt_type="HUMAN_INPUT",
                    prompt_text="choose device",
                    options_json=human_options if human_options is not None else ["yes", "no"],
                    proposal_json={"allow_custom": False} if human_options is not None else None,
                    status="WAITING",
                    expires_at=run.deadline_at,
                )
            )
        await session.commit()
        return conversation.id, run.id


def _assert_admission_stream(response: Response) -> tuple[uuid.UUID, uuid.UUID]:
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"

    events = parse_sse(response.text)
    assert events
    first = events[0]
    assert first["type"] == "run.created"
    # seq 1 是同一事务内落库的 USER_MESSAGE 业务事件；SSE 事件沿用持久化序号
    assert first["seq"] == 2
    assert first["data"]["resumed"] is False
    assert first["run_id"]
    assert uuid.UUID(first["data"]["conversation_id"])
    assert first["data"]["trace_id"]
    assert first["timestamp"]

    seqs = [event["seq"] for event in events]
    # seq 单调递增且沿用持久化序号（业务事件占号但不出现在 SSE，允许跳号）
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)
    types = [event["type"] for event in events]
    assert types.count("message.delta") == 3
    assert types[-1] == "run.completed"
    assert events[-1]["data"]["status"] == "COMPLETED"
    assert events[-1]["data"]["final_text"]

    return uuid.UUID(first["run_id"]), uuid.UUID(first["data"]["conversation_id"])


def _assert_snapshot(
    snapshot: RuntimeSnapshot, tenant: TenantContext, resolved: ResolveDefinitionResponse,
) -> None:
    assert snapshot.tenant_id == tenant.tenant_id
    assert snapshot.prompt_template_version == "1"
    assert snapshot.policy_json == _expected_policy()
    assert snapshot.agent_revision == resolved.agent.revision
    assert snapshot.model_revision == resolved.model.revision
    assert snapshot.agent_json["key"] == resolved.agent.key
    assert snapshot.skill_catalog_json[0]["key"] == resolved.skills[0].key
    assert snapshot.mcp_catalog_json[0]["key"] == resolved.mcp_servers[0].key
    assert snapshot.content_hash == _expected_hash(resolved)


async def test_create_run_streams_events_and_persists_records(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "bwrap")
    response = await client.post("/v1/runs", json=_payload(tenant), headers=_headers(tenant))
    run_id, conversation_id = _assert_admission_stream(response)
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        assert run.status == "COMPLETED"
        assert run.end_time is not None
        assert run.snapshot_id is not None
        assert run.lease_owner is None
        assert run.lease_until is None
        snapshot = await session.get(RuntimeSnapshot, run.snapshot_id)
        assert snapshot is not None
        _assert_snapshot(snapshot, tenant, resolved)

        rows = (
            await session.scalars(
                select(CanonicalEvent)
                .where(CanonicalEvent.conversation_id == conversation_id)
                .order_by(CanonicalEvent.seq)
            )
        ).all()
        business = [row for row in rows if row.stream_type is None]
        streamed = [row for row in rows if row.stream_type is not None]
        assert [row.event_type for row in business] == ["USER_MESSAGE", "ASSISTANT_MESSAGE"]
        assert [row.seq for row in business] == [1, rows[-2].seq]
        assert business[0].payload_json["text"] == "hello runtime"
        assert [row.stream_type for row in streamed] == [
            "run.created",
            "run.stage",
            "run.stage",
            "message.delta",
            "message.delta",
            "message.delta",
            "run.completed",
        ]
        # 阶段事件是 Run 级事实（不属于某次提交），其余事件都带提交链接
        assert all(row.submission_id is not None for row in rows if row.stream_type != "run.stage")
        assert all(row.submission_id is None for row in rows if row.stream_type == "run.stage")

        conversation = await session.get(Conversation, conversation_id)
        assert conversation is not None
        assert conversation.last_seq == len(rows)
        assert conversation.last_run_id == run_id


@pytest.mark.parametrize("persistent", [False, True])
async def test_fake_executor_rechecks_timeout_before_emitting_a_delta(
    resolved: ResolveDefinitionResponse, caplog: pytest.LogCaptureFixture, persistent: bool,
) -> None:
    probe = AsyncMock(side_effect=[TimeoutError(), TimeoutError() if persistent else True])
    request = ExecutorRequest(
        agent=resolved.agent, model=resolved.model, input_text="hello", is_cancel_requested=probe,
    )
    stream = FakeExecutor(request).run()
    with pytest.raises(TimeoutError if persistent else StopAsyncIteration):
        await anext(stream)
    assert probe.await_count == 2
    assert "fake_executor_cancel_probe_timeout" in caplog.text


async def test_minimal_admission_skips_sse_and_preserves_execution_and_replay(
    client: AsyncClient,
    anonymous_client: AsyncClient,
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _payload(tenant)
    payload["channel"] = {"type": "WEBCHAT", "entry_id": str(ENTRY_ID), "bot_id": "bot-1"}
    headers = {**_headers(tenant), "Idempotency-Key": "minimal-1", "Prefer": "return=minimal"}
    denied = await anonymous_client.post("/v1/runs", json=payload, headers=headers)
    assert denied.status_code == 403
    with monkeypatch.context() as patch:
        patch.delattr("muad_agent_runtime.api.runs.iter_sse_frames")
        accepted = await client.post("/v1/runs", json=payload, headers=headers)
    assert accepted.status_code == 202, accepted.text
    assert accepted.content == b"" and "content-type" not in accepted.headers
    run_id = accepted.headers[ADMISSION_RUN_ID_HEADER]
    assert accepted.headers[ADMISSION_RESUMED_HEADER] == "0"
    assert accepted.headers[ADMISSION_RUN_STATUS_HEADER] == "CREATED"
    assert json.loads(accepted.headers[ADMISSION_EXECUTION_STATUS_HEADER])["stage"] == "WAITING_RUNTIME"

    # 模拟首次回执丢失，调用方还没有 Run 身份，原请求直接重投。
    recovered = await client.post("/v1/runs", json=payload, headers=headers)
    assert recovered.status_code == 202 and recovered.headers[ADMISSION_RUN_ID_HEADER] == run_id
    conversation_id = recovered.headers[ADMISSION_CONVERSATION_ID_HEADER]
    assert conversation_id == accepted.headers[ADMISSION_CONVERSATION_ID_HEADER]

    # 即使带有同一偏好，GET 仍重放完整事件，后台执行不依赖 POST 订阅。
    stream = await client.get(f"/v1/runs/{run_id}/events", headers=headers)
    assert stream.status_code == 200, stream.text
    events = parse_sse(stream.text)
    assert events[0]["type"] == "run.created"
    assert events[0]["data"]["conversation_id"] == conversation_id
    assert events[-1]["type"] == "run.completed"

    replay = await client.post("/v1/runs", json=payload, headers=headers)
    assert replay.status_code == 202 and replay.content == b""
    assert replay.headers[ADMISSION_RUN_ID_HEADER] == run_id
    assert replay.headers[ADMISSION_RUN_STATUS_HEADER] == "COMPLETED"
    payload["message"]["text"] = "changed"
    conflict = await client.post("/v1/runs", json=payload, headers=headers)
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_MISMATCH"
    assert len(fake_resolve.calls) == 1
    await _assert_single_settlement(tenant.tenant_id)


async def _assert_single_settlement(tenant_id: str) -> None:
    async with get_session_factory()() as session:
        notices = await session.scalars(
            select(ChannelNotification.seq).where(ChannelNotification.tenant_id == tenant_id)
        )
        assert notices.all() == [1]
        counts = await session.scalars(
            select(RunAdmissionCounter.open_run_count).where(RunAdmissionCounter.tenant_id == tenant_id)
        )
        assert not any(counts)


async def test_create_run_returns_busy_when_active_run_exists(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    await _insert_run(tenant, "RUNNING")
    response = await client.post("/v1/runs", json=_payload(tenant), headers=_headers(tenant))
    assert response.status_code == 409
    assert response.json()["code"] == "RUN_BUSY"

    created = await _insert_run(tenant, "CREATED")
    created_response = await client.post(
        "/v1/runs",
        json={**_payload(tenant), "conversation_id": str(created[0])},
        headers=_headers(tenant),
    )
    assert created_response.status_code == 409
    assert created_response.json()["code"] == "RUN_BUSY"


async def test_same_key_retry_replays_even_when_winner_commits_after_claim(
    client: AsyncClient,
    tenant: TenantContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同键并发：赢家的 Run 在落败者的「开环预检 + claim」之后才提交，仍必须重放而非 RUN_BUSY。

    `_admit` 的两次同键查询都读不到行、随后 `_active_run` 却已能看到赢家的 Run——这是并发
    同键在慢机器上的真实次序。若此时直接走 `_resume_active`，同键重试会被误判成第二个 Run
    并抛 `RUN_BUSY`（b126 并发用例的偶发形态）。
    """
    payload = _payload(tenant)
    first = await client.post("/v1/runs", json=payload, headers=_headers(tenant))
    assert first.status_code == 200, first.text
    run_id = uuid.UUID(parse_sse(first.text)[0]["run_id"])

    # 首次 Run 置回非终态：等价于「赢家仍在飞」，且它的 submission 已提交。
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None and run.status == "COMPLETED"
        run.status = "RUNNING"
        run.end_time = None
        await session.commit()

    original = RunSubmissionService.find_replay_in
    misses = {"left": 2}

    async def racing(self: RunSubmissionService, *args: Any, **kwargs: Any) -> Any:
        if misses["left"] > 0:
            misses["left"] -= 1
            return None
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(RunSubmissionService, "find_replay_in", racing)

    second = await client.post("/v1/runs", json=payload, headers=_headers(tenant))
    assert second.status_code == 200, second.text
    assert uuid.UUID(parse_sse(second.text)[0]["run_id"]) == run_id
    assert misses["left"] == 0, "两次开环查询必须都已发生（否则没有覆盖并发次序）"


async def test_memory_candidate_appearing_during_credentials_is_not_consumed(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受理时没有题，凭据读取期间才出现的记忆候选不能被这条消息拒绝掉。"""
    from muad_agent_runtime.application.run_service import RunService

    conversation_id, run_id = await _insert_run(tenant, "WAITING_INPUT", resolved=resolved)
    candidate_id = uuid.uuid4()
    original = RunService._runtime_credentials

    async def insert_candidate(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        async with get_session_factory()() as session:
            session.add(
                RunInterrupt(
                    id=candidate_id,
                    tenant_id=tenant.tenant_id,
                    run_id=run_id,
                    conversation_id=conversation_id,
                    interrupt_type="MEMORY_CONFIRMATION",
                    prompt_text="保存这条记忆？",
                    options_json=[],
                    proposal_json={},
                    status="WAITING",
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                )
            )
            await session.commit()
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(RunService, "_runtime_credentials", insert_candidate)
    response = await client.post(
        "/v1/runs",
        json=_payload(tenant, "拒绝"),
        headers=_headers(tenant),
    )

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "RUN_BUSY"
    async with get_session_factory()() as session:
        candidate = await session.get(RunInterrupt, candidate_id)
        assert candidate is not None and candidate.status == "WAITING"


@pytest.mark.parametrize("channel_type", ["WEBCHAT", "MSSWWEB"])
async def test_expired_run_and_card_are_finalized_before_new_message(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
    monkeypatch: pytest.MonkeyPatch,
    channel_type: str,
) -> None:
    """卡片与 Run 都已到期、清理任务未跑：先按既有到期收尾，再按新消息受理。"""
    from muad_agent_runtime.application import run_service as run_service_module

    monkeypatch.setattr(
        run_service_module,
        "process_web_surface_channels",
        lambda: ("WEBCHAT", "MSSWWEB"),
    )
    conversation_id, old_run_id = await _insert_run(
        tenant,
        "WAITING_INPUT",
        with_interrupt=True,
        human_options=HUMAN_OPTIONS,
        resolved=resolved,
    )
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, old_run_id)
        interrupt = await session.scalar(
            select(RunInterrupt).where(RunInterrupt.run_id == old_run_id)
        )
        assert run is not None and interrupt is not None
        run.deadline_at = datetime.now(UTC) - timedelta(seconds=1)
        interrupt.expires_at = datetime.now(UTC) - timedelta(seconds=2)
        await session.commit()

    response = await client.post(
        "/v1/runs",
        json={
            "agent_id": str(tenant.agent_id),
            "platform_user_id": str(tenant.platform_user_id),
            "conversation_id": str(conversation_id),
            "channel": {
                "type": channel_type,
                "entry_id": str(ENTRY_ID),
                "bot_id": "bot-1",
            },
            "message": {"id": "expired-run-new-1", "type": "text", "text": "换个说法继续"},
        },
        headers=_headers(tenant),
    )

    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    assert events[0]["data"]["resumed"] is False
    assert uuid.UUID(events[0]["run_id"]) != old_run_id
    async with get_session_factory()() as session:
        old = await session.get(RunRecord, old_run_id)
        assert old is not None
        assert old.status == "FAILED"
        assert old.error_code == "RUN_DEADLINE_EXCEEDED"


@pytest.mark.parametrize("channel_type", ["WEBCHAT", "MSSWWEB"])
async def test_expired_web_card_restores_ordinary_input(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
    monkeypatch: pytest.MonkeyPatch,
    channel_type: str,
) -> None:
    """卡片已过期：普通消息不再是"答题"，必须恢复为普通输入。"""
    from muad_agent_runtime.application import run_service as run_service_module

    monkeypatch.setattr(
        run_service_module,
        "process_web_surface_channels",
        lambda: ("WEBCHAT", "MSSWWEB"),
    )
    conversation_id, run_id = await _insert_run(
        tenant,
        "WAITING_INPUT",
        with_interrupt=True,
        human_options=HUMAN_OPTIONS,
        resolved=resolved,
    )
    async with get_session_factory()() as session:
        interrupt = await session.scalar(select(RunInterrupt).where(RunInterrupt.run_id == run_id))
        assert interrupt is not None
        interrupt.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()

    response = await client.post(
        "/v1/runs",
        json={
            "agent_id": str(tenant.agent_id),
            "platform_user_id": str(tenant.platform_user_id),
            "conversation_id": str(conversation_id),
            "channel": {
                "type": channel_type,
                "entry_id": str(ENTRY_ID),
                "bot_id": "bot-1",
            },
            "message": {"id": "web-expired-card-1", "type": "text", "text": "换个说法继续"},
        },
        headers=_headers(tenant),
    )

    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    assert events[0]["data"]["resumed"] is True
    assert events[0]["run_id"] == str(run_id)
    assert events[-1]["type"] == "run.completed"


async def test_memory_proposal_swap_between_precheck_and_write_is_not_answered(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受理时看到的记忆候选 A 在写事务前被 B 顶替：原消息不能拒绝 B。"""
    from muad_agent_runtime.application.run_service import RunService

    conversation_id, run_id = await _insert_run(tenant, "WAITING_INPUT", resolved=resolved)
    async with get_session_factory()() as session:
        first = RunInterrupt(
            tenant_id=tenant.tenant_id,
            run_id=run_id,
            conversation_id=conversation_id,
            interrupt_type="MEMORY_CONFIRMATION",
            prompt_text="保存这条记忆？",
            options_json=[],
            proposal_json={
                "submission_id": str(uuid.uuid4()),
                "evidence": {"source_event_id": str(uuid.uuid4())},
            },
            status="WAITING",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        session.add(first)
        await session.commit()
        first_id = first.id
    second_id = uuid.uuid4()

    original_resume_active = RunService._resume_active

    async def swap_before_write(self, active, *args, **kwargs):  # type: ignore[no-untyped-def]
        async with get_session_factory()() as session:
            row = await session.get(RunInterrupt, first_id)
            assert row is not None
            row.status = "RESOLVED"
            row.resolution_json = {"outcome": "REJECTED"}
            session.add(
                RunInterrupt(
                    id=second_id,
                    tenant_id=tenant.tenant_id,
                    run_id=run_id,
                    conversation_id=conversation_id,
                    interrupt_type="MEMORY_CONFIRMATION",
                    prompt_text="保存这条新记忆？",
                    options_json=[],
                    proposal_json={
                        "submission_id": str(uuid.uuid4()),
                        "evidence": {"source_event_id": str(uuid.uuid4())},
                    },
                    status="WAITING",
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                )
            )
            await session.commit()
        return await original_resume_active(self, active, *args, **kwargs)

    monkeypatch.setattr(RunService, "_resume_active", swap_before_write)
    response = await client.post(
        "/v1/runs",
        json=_payload(tenant, "拒绝"),
        headers=_headers(tenant),
    )

    assert response.status_code == 410, response.text
    assert response.json()["code"] == "MEMORY_CONFIRMATION_EXPIRED"
    async with get_session_factory()() as session:
        second = await session.get(RunInterrupt, second_id)
        assert second is not None and second.status == "WAITING", "候选 B 不能被 A 的答案消费"


async def test_create_run_auto_resumes_waiting_input_run(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
) -> None:
    conversation_id, run_id = await _insert_run(
        tenant, "WAITING_INPUT", with_interrupt=True, resolved=resolved
    )
    response = await client.post(
        "/v1/runs",
        json=_payload(tenant, "choose device 1"),
        headers=_headers(tenant),
    )
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    assert events[0]["type"] == "run.created"
    assert events[0]["data"]["resumed"] is True
    assert events[0]["run_id"] == str(run_id)
    assert events[-1]["type"] == "run.completed"
    assert events[-1]["data"]["status"] == "COMPLETED"

    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        assert run.status == "COMPLETED"

        interrupt = await session.scalar(select(RunInterrupt).where(RunInterrupt.run_id == run_id))
        assert interrupt is not None
        assert interrupt.status == "RESOLVED"
        assert interrupt.resolution_json == {
            "input": "choose device 1",
            "selections": [],
        }
        assert interrupt.resolved_at is not None

        rows = (
            await session.scalars(
                select(CanonicalEvent)
                .where(CanonicalEvent.conversation_id == conversation_id)
                .order_by(CanonicalEvent.seq)
            )
        ).all()
        conversation = await session.get(Conversation, conversation_id)
        assert conversation is not None
        assert conversation.last_seq == len(rows)


HUMAN_OPTIONS = [
    {"id": "device-1", "name": "设备一"},
    {"id": "device-2", "name": "设备二"},
]


async def test_waiting_input_ordinary_text_is_consumed_as_a_lenient_answer(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
) -> None:
    """普通提问不因“不是合法选项”拒绝：任何非空文本都消费中断，交给模型解释。"""
    _, run_id = await _insert_run(
        tenant,
        "WAITING_INPUT",
        with_interrupt=True,
        human_options=HUMAN_OPTIONS,
        resolved=resolved,
    )

    response = await client.post(
        "/v1/runs",
        json=_payload(tenant, "设备四"),
        headers=_headers(tenant),
    )

    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    assert events[0]["data"]["resumed"] is True
    async with get_session_factory()() as session:
        interrupt = await session.scalar(select(RunInterrupt).where(RunInterrupt.run_id == run_id))
        assert interrupt is not None and interrupt.status == "RESOLVED"
        assert interrupt.resolution_json == {
            "input": "设备四",
            "selections": [],
            "custom": ["设备四"],
        }


async def test_waiting_input_position_answer_resolves_with_selections(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
) -> None:
    _, run_id = await _insert_run(
        tenant,
        "WAITING_INPUT",
        with_interrupt=True,
        human_options=HUMAN_OPTIONS,
        resolved=resolved,
    )

    response = await client.post(
        "/v1/runs",
        json=_payload(tenant, "选 2"),
        headers=_headers(tenant),
    )

    assert response.status_code == 200
    events = parse_sse(response.text)
    assert events[0]["data"]["resumed"] is True
    async with get_session_factory()() as session:
        interrupt = await session.scalar(select(RunInterrupt).where(RunInterrupt.run_id == run_id))
        assert interrupt is not None and interrupt.status == "RESOLVED"
        assert interrupt.resolution_json == {
            "input": "选 2",
            "selections": [{"number": 2, "id": "device-2", "label": "设备二"}],
        }


async def test_create_run_idempotency_key_replays_persisted_stream(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    """[B-01] 同 key 同指纹：200 重放已持久化事件，不创建新 Run/不二次执行。"""
    payload = _payload(tenant)
    headers = {**_headers(tenant), "Idempotency-Key": "create-idem-1"}
    statements: list[str] = []

    async def submit() -> Response:
        return await client.post("/v1/runs", json=payload, headers=headers)

    first = await _capture_sql(statements, submit)
    assert first.status_code == 200
    first_events = parse_sse(first.text)
    inserts = [s for s in statements if "INSERT INTO runtime.run_record " in s]
    assert len(inserts) == 1 and "snapshot_id" in inserts[0]
    snapshots = [s for s in statements if "INSERT INTO runtime.runtime_snapshot " in s]
    assert len(snapshots) == 1 and statements.index(snapshots[0]) < statements.index(inserts[0])
    # 即使回填藏在多列 SET 的末尾也应拦截，WHERE 或 RETURNING 投影不算写入。
    assert not any(
        re.search(r"\bsnapshot_id\s*=", sql.partition(" WHERE ")[0])
        for sql in statements
        if "UPDATE runtime.run_record SET " in sql
    )
    statements.clear()
    second = await _capture_sql(statements, submit)
    assert not any("INSERT INTO runtime.runtime_snapshot" in s for s in statements)
    assert second.status_code == 200
    second_events = parse_sse(second.text)
    assert [event["seq"] for event in second_events] == [event["seq"] for event in first_events]
    assert [event["type"] for event in second_events] == [event["type"] for event in first_events]

    async with get_session_factory()() as session:
        run_id = uuid.UUID(first_events[0]["run_id"])
        count = await session.scalar(
            select(sa.func.count()).select_from(RunRecord).where(RunRecord.tenant_id == tenant.tenant_id)
        )
        assert count == 1
        run = await session.get(RunRecord, run_id)
        assert run is not None and run.snapshot_id is not None


async def test_first_event_failure_rolls_back_admission_and_published_upload(
    client: AsyncClient, tenant: TenantContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARTIFACT_ROOT", str(tmp_path))
    entry = await uploads._seed_entry(tenant.tenant_id, agent_id=tenant.agent_id)
    try:
        upload_id = await uploads._register(client, tenant, tmp_path, entry_id=entry)
        conversation = await uploads._seed_conversation(tenant, entry_id=entry)
        body = uploads._run_payload(
            tenant, conversation_id=conversation, entry_id=entry, upload_ids=[upload_id]
        )
        headers = {**_headers(tenant), "Idempotency-Key": uuid.uuid4().hex}
        published: list[Path] = []

        def fail_first_event(_conn: object, _cursor: object, sql: str, *_args: object) -> None:
            if "INSERT INTO runtime.canonical_event " in sql:
                published.extend(path for path in (tmp_path / "runs").rglob("*") if path.is_file())
                raise AppError(ErrorCode.RUN_BUSY)

        engine = get_engine().sync_engine
        event.listen(engine, "after_cursor_execute", fail_first_event)
        try:
            failed = await client.post("/v1/runs", json=body, headers=headers)
        finally:
            event.remove(engine, "after_cursor_execute", fail_first_event)
        assert failed.status_code == 409 and failed.json()["code"] == "RUN_BUSY"
        assert len(published) == 1 and not published[0].exists()
        assert await uploads._artifact_rows(tenant.tenant_id) == []
        async with get_session_factory()() as session:
            for model in (
                RunRecord, RuntimeSnapshot, RunSubmission, CanonicalEvent,
                RunAdmissionCounter, ChannelNotification,
            ):
                assert await session.scalar(
                    select(model.id).where(model.tenant_id == tenant.tenant_id).limit(1)
                ) is None, model.__name__
            row = await session.get(Conversation, conversation)
            assert row is not None and row.last_seq == 0 and row.last_run_id is None

        retried = await client.post("/v1/runs", json=body, headers=headers)
        assert retried.status_code == 200 and parse_sse(retried.text)[-1]["type"] == "run.completed"
        await _assert_single_settlement(tenant.tenant_id)
        (artifact,) = await uploads._artifact_rows(tenant.tenant_id)
        assert (tmp_path / artifact.storage_key).read_bytes() == uploads.DOC_BYTES
    finally:
        await uploads._purge_tenant(tenant.tenant_id)


async def test_create_run_same_key_different_fingerprint_conflicts(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    payload = _payload(tenant)
    headers = {**_headers(tenant), "Idempotency-Key": "create-idem-2"}
    first = await client.post("/v1/runs", json=payload, headers=headers)
    assert first.status_code == 200

    changed = {**payload, "message": {**payload["message"], "text": "different text"}}
    second = await client.post("/v1/runs", json=changed, headers=headers)
    assert second.status_code == 409
    assert second.json()["code"] == "IDEMPOTENCY_MISMATCH"


async def test_create_run_same_key_with_a_different_attachment_conflicts(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    """[审查 2026-10-06] 同 key 换了附件 ⇒ `IDEMPOTENCY_MISMATCH`（不得当成同一请求重放）。

    指纹此前只覆盖文本与 message_id：换了附件会被静默丢掉（重放第一个 Run 的结果），用户以为
    自己把文件发出去了。
    """
    payload = _payload(tenant)
    payload["message"] = {
        **payload["message"],
        "type": "attachment",
        "attachments": [_attachment_ref("inbound/a/0")],
    }
    headers = {**_headers(tenant), "Idempotency-Key": "create-idem-attachment"}
    first = await client.post("/v1/runs", json=payload, headers=headers)
    assert first.status_code == 200, first.text

    changed = {
        **payload,
        "message": {
            **payload["message"],
            "attachments": [_attachment_ref("inbound/b/1")],
        },
    }
    second = await client.post("/v1/runs", json=changed, headers=headers)
    assert second.status_code == 409
    assert second.json()["code"] == "IDEMPOTENCY_MISMATCH"


async def test_create_run_same_key_for_another_recipient_conflicts(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    """[审查 2026-10-06] 同 key 换了接收方 ⇒ `IDEMPOTENCY_MISMATCH`。

    投递路由（`bot_id` / `external_user_id` / 外部会话）此前不在指纹里：同 key 的重放会把回复
    发给**上一个人**。
    """
    payload = _payload(tenant)
    headers = {**_headers(tenant), "Idempotency-Key": "create-idem-route"}
    first = await client.post("/v1/runs", json=payload, headers=headers)
    assert first.status_code == 200, first.text

    changed = {
        **payload,
        "channel": {**payload["channel"], "external_user_id": "another-user"},
    }
    second = await client.post("/v1/runs", json=changed, headers=headers)
    assert second.status_code == 409
    assert second.json()["code"] == "IDEMPOTENCY_MISMATCH"


async def test_cancel_active_without_active_run_returns_not_found(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    response = await client.post(
        "/v1/runs/cancel-active",
        **stop_request(_headers(tenant), {
            "agent_id": str(tenant.agent_id),
            "platform_user_id": str(tenant.platform_user_id),
            "source": {"entry_id": str(ENTRY_ID), "external_thread_id": "ext-1"},
        }),
    )
    assert response.status_code == 404
    assert response.json()["code"] == "NO_ACTIVE_RUN"


async def test_cancel_active_cancels_waiting_input_run_immediately(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    _, run_id = await _insert_run(tenant, "WAITING_INPUT", with_interrupt=True)
    response = await client.post(
        "/v1/runs/cancel-active",
        **stop_request(_headers(tenant), {
            "agent_id": str(tenant.agent_id),
            "platform_user_id": str(tenant.platform_user_id),
            "source": {"entry_id": str(ENTRY_ID), "external_thread_id": "ext-1"},
        }),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data == {"run_id": str(run_id), "status": "CANCELLED"}

    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None
        assert run.status == "CANCELLED"
        assert run.end_time is not None


async def test_cancel_run_is_idempotent_for_terminal_run(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    _, run_id = await _insert_run(tenant, "COMPLETED")
    response = await client.post(f"/v1/runs/{run_id}/cancel", headers=_headers(tenant))
    assert response.status_code == 200
    assert response.json()["data"]["status"] == "COMPLETED"


async def test_get_run_returns_status_and_snapshot_summary(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    started = await client.post("/v1/runs", json=_payload(tenant), headers=_headers(tenant))
    assert started.status_code == 200, started.text
    run_id = parse_sse(started.text)[0]["run_id"]

    response = await client.get(f"/v1/runs/{run_id}", headers=_headers(tenant))
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["run_id"] == run_id
    assert data["status"] == "COMPLETED"
    assert data["cancel_requested"] is False
    assert data["trace_id"]
    assert data["snapshot"]["content_hash"].startswith("sha256:")
    assert data["snapshot"]["prompt_template_version"] == "1"
    serialized = json.dumps(data)
    assert "api_key" not in serialized
    assert "model_json" not in serialized

    missing = await client.get(f"/v1/runs/{uuid.uuid4()}", headers=_headers(tenant))
    assert missing.status_code == 404
    assert missing.json()["code"] == "COMMON_NOT_FOUND"


async def _seed_waiting_run(
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
    *,
    status: str = "WAITING_TOOL",
    operations: Sequence[tuple[CompletionMode, OperationStatus]] = (),
    wait_generation: int = 0,
    ready: bool = False,
    with_interrupt: bool = False,
    waiting_event: int = 0,
) -> uuid.UUID:
    """种一个等待中的 Run：operation 依赖、检查点、等待起点事件/中断；返回 run_id。"""
    conversation_id, run_id = await _insert_run(
        tenant, status, with_interrupt=with_interrupt, resolved=resolved
    )
    session_factory = get_session_factory()
    async with session_factory() as session:
        async with session.begin():
            run = await session.get(RunRecord, run_id)
            assert run is not None and run.snapshot_id is not None
            for mode, op_status in operations:
                session.add(
                    ToolOperation(
                        tenant_id=tenant.tenant_id,
                        run_id=run_id,
                        actor_user_id=tenant.platform_user_id,
                        source_tool_call_id=f"call-{uuid.uuid4().hex[:8]}",
                        completion_mode=mode,
                        status=op_status,
                        task_snapshot_hash="sha256:" + "a" * 64,
                        submission_json={"input": "submission-canary"},
                        input_hash="sha256:" + "b" * 64,
                    )
                )
            if ready or wait_generation:
                session.add(
                    RunContinuation(
                        tenant_id=tenant.tenant_id,
                        run_id=run_id,
                        snapshot_id=run.snapshot_id,
                        wait_generation=wait_generation,
                        ready=ready,
                        context_upto_seq=0,
                        runner_state_json={},
                    )
                )
            if waiting_event:
                session.add(
                    CanonicalEvent(
                        tenant_id=tenant.tenant_id,
                        conversation_id=conversation_id,
                        run_id=run_id,
                        seq=waiting_event,
                        event_type="RUN_WAITING_TOOL",
                        stream_type="run.waiting_tool",
                        payload_json={"event_version": 1},
                    )
                )
    return run_id


async def test_get_run_reports_waiting_tool_projection(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
) -> None:
    """API-05：等待起点/原因与 pending 计数；只读投影不含 input/结果/提交 JSON。"""
    run_id = await _seed_waiting_run(
        tenant,
        resolved,
        operations=[
            (CompletionMode.JOIN, OperationStatus.SUBMIT_PENDING),
            (CompletionMode.DETACH, OperationStatus.SUBMIT_PENDING),
            (CompletionMode.JOIN, OperationStatus.TASK_ACCEPTED),
            (CompletionMode.JOIN, OperationStatus.COMPLETED),
        ],
        wait_generation=2,
        waiting_event=1,
    )

    response = await client.get(f"/v1/runs/{run_id}", headers=_headers(tenant))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "WAITING_TOOL"
    assert data["waiting_reason"] == "SUBMISSION"
    # 未终态 JOIN：SUBMIT_PENDING + TASK_ACCEPTED；COMPLETED 不再算依赖
    assert data["pending_join_count"] == 2
    assert data["pending_submission_count"] == 2
    assert data["continuation_count"] == 2
    assert data["waiting_since"] is not None
    assert data["deadline_at"] is not None
    assert "submission-canary" not in response.text
    assert "pending input" not in response.text


async def test_get_run_reports_resume_ready_and_task_result_reasons(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
) -> None:
    """结果已到但尚未 claim ⇒ RESUME_READY；只有待定 JOIN 任务 ⇒ TASK_RESULT。"""
    ready_run = await _seed_waiting_run(
        tenant,
        resolved,
        operations=[(CompletionMode.JOIN, OperationStatus.RESULT_RECEIVED)],
        wait_generation=1,
        ready=True,
    )
    task_run = await _seed_waiting_run(
        tenant,
        resolved,
        operations=[(CompletionMode.JOIN, OperationStatus.RUNNING)],
        wait_generation=1,
    )
    bare_run = await _seed_waiting_run(tenant, resolved)

    ready = (await client.get(f"/v1/runs/{ready_run}", headers=_headers(tenant))).json()["data"]
    assert ready["waiting_reason"] == "RESUME_READY"
    assert ready["pending_join_count"] == 1 and ready["pending_submission_count"] == 0

    pending = (await client.get(f"/v1/runs/{task_run}", headers=_headers(tenant))).json()["data"]
    assert pending["waiting_reason"] == "TASK_RESULT"
    assert pending["pending_join_count"] == 1 and pending["pending_submission_count"] == 0

    # 无任何依赖的 WAITING_TOOL（不应发生但必须安全）：原因与计数都为空，不编造等待对象
    bare = (await client.get(f"/v1/runs/{bare_run}", headers=_headers(tenant))).json()["data"]
    assert bare["waiting_reason"] is None
    assert bare["pending_join_count"] == 0 and bare["pending_submission_count"] == 0


async def test_get_run_waiting_input_and_terminal_have_no_waiting_reason(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
) -> None:
    """WAITING_INPUT 与终态都不套用 WAITING_TOOL 的原因；等待起点取等待中断时间。"""
    waiting_input = await _seed_waiting_run(tenant, resolved, status="WAITING_INPUT", with_interrupt=True)
    completed = await _seed_waiting_run(tenant, resolved, status="COMPLETED")

    input_data = (await client.get(f"/v1/runs/{waiting_input}", headers=_headers(tenant))).json()["data"]
    assert input_data["status"] == "WAITING_INPUT"
    assert input_data["waiting_reason"] is None
    assert input_data["waiting_since"] is not None
    assert input_data["pending_join_count"] == 0 and input_data["pending_submission_count"] == 0
    assert input_data["continuation_count"] == 0

    done = (await client.get(f"/v1/runs/{completed}", headers=_headers(tenant))).json()["data"]
    assert done["waiting_reason"] is None and done["waiting_since"] is None


async def test_create_conversation_returns_conversation(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    response = await client.post(
        "/v1/conversations",
        json={
            "agent_id": str(tenant.agent_id),
            "platform_user_id": str(tenant.platform_user_id),
            "channel": {"type": "WECOM", "entry_id": str(ENTRY_ID), "bot_id": "bot-1"},
        },
        headers=_headers(tenant),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["agent_id"] == str(tenant.agent_id)
    assert data["user_id"] == str(tenant.platform_user_id)
    assert data["status"] == "ACTIVE"
    assert data["last_seq"] == 0
    assert data["last_run_id"] is None


async def test_create_conversation_replays_by_idempotency_key(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    """design §3.4.2：同 key 同指纹重放首次会话；异指纹 409；无 key 仍每次新建。"""
    body = {
        "agent_id": str(tenant.agent_id),
        "platform_user_id": str(tenant.platform_user_id),
        "channel": {"type": "WECOM", "entry_id": str(ENTRY_ID), "bot_id": "bot-1"},
    }
    key = f"conv-{uuid.uuid4().hex[:8]}"
    keyed = {**_headers(tenant), "Idempotency-Key": key}

    first = await client.post("/v1/conversations", json=body, headers=keyed)
    replay = await client.post("/v1/conversations", json=body, headers=keyed)
    assert first.status_code == 200, first.text
    assert replay.status_code == 200, replay.text
    assert first.json()["data"] == replay.json()["data"]

    mismatch = await client.post(
        "/v1/conversations",
        json={
            "agent_id": str(tenant.agent_id),
            "platform_user_id": str(uuid.uuid4()),
            "channel": {"type": "WECOM", "entry_id": str(ENTRY_ID), "bot_id": "bot-1"},
        },
        headers=keyed,
    )
    assert mismatch.status_code == 409, mismatch.text
    assert mismatch.json()["code"] == "IDEMPOTENCY_MISMATCH"

    without_key = await client.post("/v1/conversations", json=body, headers=_headers(tenant))
    assert without_key.status_code == 200
    assert without_key.json()["data"]["conversation_id"] != first.json()["data"]["conversation_id"]


def _webchat_creation(tenant: TenantContext, entry_id: uuid.UUID) -> dict[str, object]:
    return {
        "agent_id": str(tenant.agent_id),
        "platform_user_id": str(tenant.platform_user_id),
        "channel": {
            "type": "WEBCHAT", "entry_id": str(entry_id),
            "bot_id": "web", "external_conversation_id": "thread-1",
        },
    }


async def _check_creation(tenant: TenantContext, winner: uuid.UUID) -> None:
    async with get_session_factory()() as db:
        for model, column in (
            (Conversation, Conversation.id),
            (ChannelConversation, ChannelConversation.conversation_id),
            (RunSubmission, RunSubmission.conversation_id),
        ):
            rows = await db.scalars(select(column).where(
                model.tenant_id == tenant.tenant_id, model.is_deleted.is_(False),
            ))
            assert rows.all() == [winner]


@pytest.mark.parametrize("case", ["flush", "commit", "mismatch", "rollback"])
async def test_create_conversation_two_misses(
    client: AsyncClient, tenant: TenantContext, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """Two real HTTP requests miss the receipt before either can create the conversation."""
    pids: list[int] = []
    entered, release = asyncio.Event(), asyncio.Event()
    original = RunService._open_entry_conversation

    async def after_miss(service: RunService, scope: ConversationScope) -> Conversation:
        raw = await (await service._session.connection()).get_raw_connection()
        pids.append(raw.driver_connection.get_server_pid())
        if len(pids) == 1:
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=10)
        result = await original(service, scope)
        if not release.is_set() and case == "rollback":
            await service._session.rollback()
            raise AppError(ErrorCode.COMMON_CONFLICT)
        if release.is_set() and case == "commit":
            # Leave this session's receipt pending until commit's implicit ORM flush.
            monkeypatch.setattr(service._session, "flush", AsyncMock())
        return result

    monkeypatch.setattr(RunService, "_open_entry_conversation", after_miss)
    body = _webchat_creation(tenant, ENTRY_ID)
    other = _webchat_creation(tenant, uuid.uuid4()) if case == "mismatch" else body
    headers = {**_headers(tenant), "Idempotency-Key": str(uuid.uuid4())}
    async with (
        serve_bound(app) as url,
        AsyncClient(base_url=url, headers=client.headers, trust_env=False) as http,
    ):
        slow = asyncio.create_task(http.post("/v1/conversations", headers=headers, json=other))
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            first = await http.post("/v1/conversations", headers=headers, json=body)
        finally:
            release.set()
            late = await slow
        replay = await http.post("/v1/conversations", headers=headers, json=body)
    assert len(set(pids)) == 2
    assert first.status_code == (409 if case == "rollback" else 200)
    assert late.status_code == (409 if case == "mismatch" else 200)
    if case == "mismatch":
        assert late.json()["code"] == "IDEMPOTENCY_MISMATCH"
    winner = replay.json()["data"]["conversation_id"]
    assert all(r.json()["data"] == replay.json()["data"] for r in (first, late) if r.is_success)
    await _check_creation(tenant, uuid.UUID(winner))


@pytest.mark.parametrize("other_constraint", [False, True])
async def test_conversation_integrity_error_without_winner(
    client: AsyncClient, tenant: TenantContext, other_constraint: bool,
) -> None:
    """Inject a duplicate in one transaction, so rollback leaves no winner to replay."""
    def duplicate(mapper: sa.orm.Mapper[RunSubmission], conn: sa.Connection, row: RunSubmission) -> None:
        conn.execute(sa.insert(RunSubmission).values(
            id=row.id if other_constraint else uuid.uuid4(),
            tenant_id=row.tenant_id, actor_user_id=row.actor_user_id,
            idempotency_key=str(uuid.uuid4()) if other_constraint else row.idempotency_key,
            endpoint=row.endpoint, request_fingerprint=row.request_fingerprint,
        ))

    headers = {**_headers(tenant), "Idempotency-Key": str(uuid.uuid4())}
    body = _webchat_creation(tenant, ENTRY_ID)
    event.listen(RunSubmission, "after_insert", duplicate)
    try:
        if other_constraint:
            with pytest.raises(sa.exc.IntegrityError):
                await client.post("/v1/conversations", headers=headers, json=body)
        else:
            failed = await client.post("/v1/conversations", headers=headers, json=body)
            assert failed.status_code == 409
            assert failed.json()["code"] == "COMMON_CONFLICT"
    finally:
        event.remove(RunSubmission, "after_insert", duplicate)
    retry = await client.post("/v1/conversations", headers=headers, json=body)
    assert retry.status_code == 200
    await _check_creation(tenant, uuid.UUID(retry.json()["data"]["conversation_id"]))


async def test_conversation_commit_reply_lost(
    client: AsyncClient, tenant: TenantContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = RunService._open_entry_conversation
    created: list[uuid.UUID] = []

    async def lose_reply(service: RunService, scope: ConversationScope) -> Conversation:
        result = await original(service, scope)
        commit = service._session.commit

        async def disconnect() -> None:
            await commit()
            raise ConnectionResetError("commit acknowledgement lost")

        created.append(result.id)
        monkeypatch.setattr(service._session, "commit", disconnect)
        return result

    headers = {**_headers(tenant), "Idempotency-Key": str(uuid.uuid4())}
    body = _webchat_creation(tenant, ENTRY_ID)
    monkeypatch.setattr(RunService, "_open_entry_conversation", lose_reply)
    with pytest.raises(ConnectionResetError):
        await client.post("/v1/conversations", headers=headers, json=body)
    retry = await client.post("/v1/conversations", headers=headers, json=body)
    assert retry.status_code == 200
    assert created == [uuid.UUID(retry.json()["data"]["conversation_id"])]
    await _check_creation(tenant, created[0])


async def test_creation_replay_preserves_receipt_after_another_window_used_conversation(
    client: AsyncClient, tenant: TenantContext,
) -> None:
    headers = {**_headers(tenant), "Idempotency-Key": str(uuid.uuid4())}
    body = _webchat_creation(tenant, ENTRY_ID)
    first = await client.post("/v1/conversations", headers=headers, json=body)
    assert first.status_code == 200
    receipt = first.json()["data"]
    assert receipt["title"] is None and receipt["create_time"] == receipt["update_time"]
    winner = uuid.UUID(receipt["conversation_id"])
    current_run = uuid.uuid4()
    async with get_session_factory()() as db, db.begin():
        await db.execute(sa.update(Conversation).where(
            Conversation.tenant_id == tenant.tenant_id, Conversation.id == winner,
        ).values(
            title="另一窗口的问题", last_seq=12, last_run_id=current_run, status="ARCHIVED",
            update_time=Conversation.create_time + timedelta(minutes=1),
        ))

    replay = await client.post("/v1/conversations", headers=headers, json=body)
    assert replay.status_code == 200
    assert replay.json()["data"] == receipt
    async with get_session_factory()() as db:
        row = await db.scalar(select(Conversation).where(
            Conversation.tenant_id == tenant.tenant_id, Conversation.id == winner,
        ))
        assert row is not None
        assert (row.title, row.status) == ("另一窗口的问题", "ARCHIVED")
        assert (row.last_seq, row.last_run_id) == (12, current_run)
        assert row.update_time == row.create_time + timedelta(minutes=1)
    await _check_creation(tenant, winner)


@pytest.mark.parametrize("field", [
    "agent_id", "user_id", "external_thread_id", "channel_account_id", "actor_user_id", "is_deleted",
])
async def test_conversation_replay_rechecks_linked_row(
    client: AsyncClient, tenant: TenantContext, field: str,
) -> None:
    headers = {**_headers(tenant), "Idempotency-Key": str(uuid.uuid4())}
    body = _webchat_creation(tenant, ENTRY_ID)
    first = await client.post("/v1/conversations", headers=headers, json=body)
    winner = uuid.UUID(first.json()["data"]["conversation_id"])
    value = {"external_thread_id": "other", "is_deleted": True}.get(field, uuid.uuid4())
    async with get_session_factory()() as db:
        model = RunSubmission if field == "actor_user_id" else Conversation
        identity = RunSubmission.conversation_id if field == "actor_user_id" else Conversation.id
        await db.execute(sa.update(model).where(
            model.tenant_id == tenant.tenant_id, identity == winner,
        ).values({field: value}))
        await db.commit()
    replay = await client.post("/v1/conversations", headers=headers, json=body)
    assert replay.status_code == 404
    assert replay.json()["code"] == "COMMON_NOT_FOUND"


async def test_resolve_error_propagates_as_envelope(
    client: AsyncClient,
    tenant: TenantContext,
    fake_resolve: FakeResolveClient,
) -> None:
    fake_resolve.error = AppError(ErrorCode.AGENT_ACCESS_DENIED)
    response = await client.post("/v1/runs", json=_payload(tenant), headers=_headers(tenant))
    assert response.status_code == 403
    assert response.json()["code"] == "AGENT_ACCESS_DENIED"


async def _insert_events(
    tenant: TenantContext,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    rows: list[tuple[int, str, str, dict[str, Any]]],
) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        for seq, event_type, stream_type, payload in rows:
            session.add(
                CanonicalEvent(
                    tenant_id=tenant.tenant_id,
                    conversation_id=conversation_id,
                    run_id=run_id,
                    seq=seq,
                    event_type=event_type,
                    stream_type=stream_type,
                    payload_json=payload,
                )
            )
        await session.commit()


async def test_run_events_endpoint_replays_after_confirmed_seq_and_closes_on_terminal(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    """API-04：GET 事件流从 `after_seq` 之后回放持久事件；终态排空后关闭，不重新执行。"""
    conversation_id, run_id = await _insert_run(tenant, "COMPLETED")
    await _insert_events(
        tenant,
        conversation_id,
        run_id,
        [
            (1, "RUN_CREATED", "run.created", {"resumed": False}),
            (2, "RUN_WAITING_TOOL", "run.waiting_tool", {"status": "WAITING_TOOL"}),
            (3, "RUN_RESUMED", "run.resumed", {"execution_epoch": 2}),
            (4, "RUN_COMPLETED", "run.completed", {"status": "COMPLETED", "final_text": "ok"}),
        ],
    )

    full = await client.get(f"/v1/runs/{run_id}/events", headers=_headers(tenant))
    assert full.status_code == 200
    assert full.headers["content-type"].startswith("text/event-stream")
    assert [event["type"] for event in parse_sse(full.text)] == [
        "run.created",
        "run.waiting_tool",
        "run.resumed",
        "run.completed",
    ]

    replay = await client.get(f"/v1/runs/{run_id}/events?after_seq=2", headers=_headers(tenant))
    assert replay.status_code == 200
    events = parse_sse(replay.text)
    assert [event["type"] for event in events] == ["run.resumed", "run.completed"]
    assert [event["seq"] for event in events] == [3, 4]
    assert events[-1]["run_id"] == str(run_id)


async def test_run_events_endpoint_is_tenant_scoped_and_validates_after_seq(
    client: AsyncClient,
    tenant: TenantContext,
) -> None:
    _, run_id = await _insert_run(tenant, "COMPLETED")
    other = await client.get(
        f"/v1/runs/{run_id}/events",
        headers={"X-Tenant-Id": f"other-{uuid.uuid4().hex}"},
    )
    assert other.status_code == 404

    negative = await client.get(f"/v1/runs/{run_id}/events?after_seq=-1", headers=_headers(tenant))
    assert negative.status_code == 422


async def _capture_sql(statements: list[str], call: Any) -> Any:
    """在真实 PG 引擎上记录一次调用的 SQL 语句（同步监听器只收集，不做任何改写）。"""
    engine = get_engine()

    def capture(*args: Any) -> None:
        statements.append(str(args[2]))

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        return await call()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)


def _scope_statements(statements: list[str]) -> list[str]:
    """归属解析的业务语句：只有 run/conversation 两表（`SELECT 1` 预检不算读路径）。"""
    return [
        statement
        for statement in statements
        if "runtime.run_record" in statement or "runtime.conversation" in statement
    ]


async def test_s15_run_scope_is_bounded_and_projects_owner_facts(
    client: AsyncClient, tenant: TenantContext
) -> None:
    """API-07 打开流的归属解析：一次 JOIN（≤2 SQL），只投影核属所需的列。"""
    entry_id = uuid.uuid4()
    conversation_id, run_id = await _insert_run(tenant, "RUNNING", entry_id=entry_id)

    statements: list[str] = []

    async def fetch() -> Any:
        return await client.get(
            f"/v1/runs/{run_id}/scope",
            headers=service_headers(tenant.tenant_id),
            params={"user_id": str(tenant.platform_user_id)},
        )

    response = await _capture_sql(statements, fetch)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["run"] == {
        "run_id": str(run_id),
        "conversation_id": str(conversation_id),
        "user_id": str(tenant.platform_user_id),
    }
    assert data["conversation"] == {
        "conversation_id": str(conversation_id),
        "entry_id": str(entry_id),
        "agent_id": str(tenant.agent_id),
    }
    scope_sql = _scope_statements(statements)
    assert 1 <= len(scope_sql) <= 2, scope_sql

    denied_statements: list[str] = []

    async def fetch_denied() -> Any:
        return await client.get(
            f"/v1/runs/{run_id}/scope",
            headers=service_headers(tenant.tenant_id),
            params={"user_id": str(uuid.uuid4())},
        )

    denied = await _capture_sql(denied_statements, fetch_denied)
    assert denied.status_code == 404
    assert denied.json()["code"] == "COMMON_NOT_FOUND"
    assert len(_scope_statements(denied_statements)) <= 2, denied_statements


class _CountingOwner:
    """WebChat Owner 端口替身：只回答受理，任何 get_run 都是缺陷（计数后显式失败）。"""

    def __init__(self, admission: Any) -> None:
        self.admission = admission
        self.submit_calls: list[Any] = []
        self.get_run_calls = 0

    async def submit_run(self, request: Any, *, tenant_id: str, idempotency_key: str) -> Any:
        self.submit_calls.append((request, tenant_id, idempotency_key))
        return self.admission

    async def get_run(self, run_id: uuid.UUID, *, tenant_id: str) -> dict[str, Any]:
        self.get_run_calls += 1
        raise AssertionError("202 回执不得回读 Run（受理裁决必须自带 status/execution_status）")


class _Entries:
    def __init__(self, items: tuple[Any, ...]) -> None:
        self.items = items


def _chat_identity(tenant: TenantContext) -> Any:
    from muad_contracts.webchat import ChatAuthorizedAgent, ChatPrincipal
    from muad_im_gateway.application.chat_principal import ChatIdentity

    return ChatIdentity(
        principal=ChatPrincipal(
            tenant_id=tenant.tenant_id,
            platform_user_id=tenant.platform_user_id,
            session_id=uuid.uuid4(),
            auth_method="USER_TOKEN",
        ),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        agents=(ChatAuthorizedAgent(agent_id=tenant.agent_id, key="s15", name="S-15 Agent"),),
    )


async def test_s15_202_uses_the_admission_projection_and_never_reads_the_run(
    tenant: TenantContext,
) -> None:
    """提交（新 Run 与幂等重放）都直接用受理裁决的状态/阶段：202 之后不再 get_run。"""
    from muad_contracts import BotSnapshotItem, RunStatus
    from muad_contracts.webchat import WebchatExecutionStatus, WebchatMessageRequest
    from muad_im_gateway.application.runtime_client import RunAdmission
    from muad_im_gateway.application.webchat_service import WebchatResourceService

    entry_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    owner = _CountingOwner(
        RunAdmission(
            run_id=uuid.uuid4(),
            conversation_id=conversation_id,
            resumed=False,
            status=RunStatus.CREATED,
            execution_status=WebchatExecutionStatus(stage="RUNNING"),
        )
    )
    service = WebchatResourceService(
        runtime=owner,
        entries=_Entries(
            (
                BotSnapshotItem(
                    bot_account_id=entry_id,
                    bot_id="s15-webchat",
                    channel="WEBCHAT",
                    agent_id=tenant.agent_id,
                ),
            )
        ),
        tenant_id=tenant.tenant_id,
    )
    request = WebchatMessageRequest(
        conversation_id=conversation_id, message_id="msg-s15-core", text="S-15 提交"
    )

    accepted = await service.submit_message(
        _chat_identity(tenant), entry_id, request, idempotency_key="s15-key"
    )
    assert accepted.run_id == owner.admission.run_id
    assert accepted.conversation_id == conversation_id
    assert accepted.status == RunStatus.CREATED
    assert accepted.execution_status.stage == "RUNNING"
    submitted, tenant_id, key = owner.submit_calls[0]
    assert tenant_id == tenant.tenant_id and key == "s15-key"
    assert submitted.agent_id == tenant.agent_id
    assert submitted.channel.entry_id == entry_id
    assert submitted.channel.bot_id == "s15-webchat"

    # 幂等重放：状态取自受理裁决（这里模拟已完成的 Run），仍然不需要 get_run。
    owner.admission = RunAdmission(
        run_id=owner.admission.run_id,
        conversation_id=conversation_id,
        resumed=False,
        status=RunStatus.COMPLETED,
        execution_status=WebchatExecutionStatus(stage="COMPLETED"),
    )
    replay = await service.submit_message(
        _chat_identity(tenant), entry_id, request, idempotency_key="s15-key"
    )
    assert replay.status == RunStatus.COMPLETED
    assert replay.execution_status.stage == "COMPLETED"
    assert owner.get_run_calls == 0


async def test_s15_webchat_adapter_has_no_dead_inbound_queue() -> None:
    """WEBCHAT 入站是 SYNC（HTTP→统一核心→Runtime）：适配器不再有进程内队列/消费循环。"""
    from muad_im_gateway.channels.webchat import WebchatChannelAdapter

    adapter = WebchatChannelAdapter()
    await adapter.start()
    try:
        events = await adapter.iter_events()
        with pytest.raises(StopAsyncIteration):
            # 旧实现的 `iter_events()` 会永远挂在空队列上：超时即失败，不把 RED 变成挂起。
            await asyncio.wait_for(anext(events), timeout=1.0)
        for attribute in ("submit", "pending", "max_pending"):
            assert not hasattr(adapter, attribute), attribute
    finally:
        await adapter.stop()


@pytest.mark.parametrize("channel_type", ["WEBCHAT", "MSSWWEB"])
async def test_web_plain_message_consumes_a_waiting_question(
    client: AsyncClient,
    tenant: TenantContext,
    resolved: ResolveDefinitionResponse,
    monkeypatch: pytest.MonkeyPatch,
    channel_type: str,
) -> None:
    """WEBCHAT/MSSWWEB 的普通 /v1/runs 消息就是答案，不再要求绑定卡片的 /resume。"""
    from muad_agent_runtime.application import run_service as run_service_module

    monkeypatch.setattr(
        run_service_module,
        "process_web_surface_channels",
        lambda: ("WEBCHAT", "MSSWWEB"),
    )
    conversation_id, run_id = await _insert_run(
        tenant,
        "WAITING_INPUT",
        with_interrupt=True,
        human_options=HUMAN_OPTIONS,
        resolved=resolved,
    )
    response = await client.post(
        "/v1/runs",
        json={
            "agent_id": str(tenant.agent_id),
            "platform_user_id": str(tenant.platform_user_id),
            "conversation_id": str(conversation_id),
            "channel": {
                "type": channel_type,
                "entry_id": str(ENTRY_ID),
                "bot_id": "bot-1",
            },
            "message": {"id": "web-plain-1", "type": "text", "text": "2"},
        },
        headers=_headers(tenant),
    )
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    assert events[0]["data"]["resumed"] is True
    async with get_session_factory()() as session:
        interrupt = await session.scalar(select(RunInterrupt).where(RunInterrupt.run_id == run_id))
        assert interrupt is not None and interrupt.status == "RESOLVED"
        assert interrupt.resolution_json == {
            "input": "2",
            "selections": [{"number": 2, "id": "device-2", "label": "设备二"}],
        }


def _stop_payload(tenant: TenantContext) -> dict[str, object]:
    return {
        "agent_id": str(tenant.agent_id),
        "platform_user_id": str(tenant.platform_user_id),
        "source": {"entry_id": str(ENTRY_ID), "external_thread_id": "ext-1"},
    }


async def _assert_untouched(run_id: uuid.UUID) -> None:
    async with get_session_factory()() as session:
        run = await session.get(RunRecord, run_id)
        assert run is not None and not run.cancel_requested and run.status == "WAITING_INPUT"


async def test_same_stop_concurrently_replays_first_target_without_starting_new_segment(
    client: AsyncClient, tenant: TenantContext,
) -> None:
    from muad_agent_runtime.application.run_service import read_segment_start

    conversation_id, first = await _insert_run(tenant, "WAITING_INPUT", with_interrupt=True)
    original = uuid.uuid4()
    async with get_session_factory()() as session:
        session.add(RunSubmission(
            id=original, tenant_id=tenant.tenant_id, idempotency_key=uuid.uuid4().hex,
            endpoint="create-run", request_fingerprint="original", actor_user_id=tenant.platform_user_id,
            run_id=first, conversation_id=conversation_id,
        ))
        await session.commit()
    command = stop_command()
    data = stop_request(_headers(tenant), _stop_payload(tenant), command)
    path = "/v1/runs/cancel-active"
    results = await asyncio.gather(*(client.post(path, **data) for _ in range(4)))
    for response in results:
        assert response.status_code == 200
        assert response.json()["data"] == {"run_id": str(first), "status": "CANCELLED"}
    async with get_session_factory()() as session:
        row = (await session.scalars(select(RunSubmission).where(
            RunSubmission.tenant_id == tenant.tenant_id, RunSubmission.endpoint == "cancel-active",
        ))).one()
        assert row.run_id is None and row.conversation_id is None and row.status == "CLOSED"
        assert row.terminal_result_json == results[0].json()["data"]
        target = await session.get(RunRecord, first)
        assert target and (await read_segment_start(session, target))[0] == original
    _, later = await _insert_run(tenant, "WAITING_INPUT", with_interrupt=True)
    for verify in (True, False):
        repeated = command.model_copy(update={"received_at": datetime.now(UTC), "verify_only": verify})
        replay = await client.post(path, **stop_request(_headers(tenant), _stop_payload(tenant), repeated))
        assert replay.json()["data"] == results[0].json()["data"]
    await _assert_untouched(later)


async def test_no_active_stop_is_durable_and_rebinding_conflicts(
    client: AsyncClient, tenant: TenantContext,
) -> None:
    path = "/v1/runs/cancel-active"
    command = stop_command()
    data = stop_request(_headers(tenant), _stop_payload(tenant), command)
    assert (await client.post(path, **data)).status_code == 404
    _, later = await _insert_run(tenant, "WAITING_INPUT", with_interrupt=True)
    assert (await client.post(path, **data)).json()["code"] == "NO_ACTIVE_RUN"
    for field in ("agent_id", "platform_user_id", "source"):
        changed = _stop_payload(tenant)
        changed[field] = {"entry_id": str(uuid.uuid4())} if field == "source" else str(uuid.uuid4())
        conflict = await client.post(path, **stop_request(_headers(tenant), changed, command))
        assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_MISMATCH"
    await _assert_untouched(later)
    async with get_session_factory()() as session:
        row = (await session.scalars(select(RunSubmission).where(
            RunSubmission.tenant_id == tenant.tenant_id, RunSubmission.endpoint == "cancel-active",
        ))).one()
        assert row.status == "REJECTED" and row.run_id is None and row.conversation_id is None
        row.is_deleted = True
        await session.commit()
    assert (await client.post(path, **data)).status_code == 204
    await _assert_untouched(later)
    other = command.model_copy(update={"bot_id": "other"})
    assert other.key(tenant.tenant_id) != command.key(tenant.tenant_id)
    accepted = await client.post(path, **stop_request(_headers(tenant), _stop_payload(tenant), other))
    assert accepted.json()["data"]["run_id"] == str(later)


async def test_only_fresh_original_stop_can_make_a_decision(
    client: AsyncClient, tenant: TenantContext,
) -> None:
    _, later = await _insert_run(tenant, "WAITING_INPUT", with_interrupt=True)
    path = "/v1/runs/cancel-active"
    command = stop_command()
    for delta in (
        {"verify_only": True}, {"received_at": datetime.fromtimestamp(0, UTC)},
        {"received_at": None}, {"received_at": datetime.now(UTC) + timedelta(days=2)},
    ):
        data = stop_request(_headers(tenant), _stop_payload(tenant), command.model_copy(update=delta))
        assert (await client.post(path, **data)).status_code == 204
    invalid = stop_request(_headers(tenant), _stop_payload(tenant), command)
    invalid["headers"]["Idempotency-Key"] = "unrelated"
    assert (await client.post(path, **invalid)).status_code in (400, 409, 422)
    await _assert_untouched(later)
