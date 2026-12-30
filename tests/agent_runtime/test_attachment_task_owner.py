"""任务产物：owner 读取/列表一致性与精确归属（真实 PostgreSQL）。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from muad_agent_core.tools import ToolCall, ToolRegistry
from muad_agent_runtime.application.attachments.reference import attachment_ref
from muad_agent_runtime.application.attachments.tools import AttachmentToolSet
from muad_agent_runtime.application.delivery_lease import delivery_policy_from_settings
from muad_agent_runtime.application.message_delivery import (
    MessageDeliveryPayload,
    MessageDeliveryService,
    enqueue_message_delivery,
)
from muad_agent_runtime.application.message_delivery_pump import (
    DeliveryPumpPolicy,
    GatewayMessageDeliverySender,
    MessageDeliveryPump,
)
from muad_agent_runtime.application.message_delivery_registration import enqueue_task_message_delivery
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.gateway_delivery_client import GatewayDeliveryClient
from muad_agent_runtime.infrastructure.models.runtime import Artifact, MessageDelivery
from muad_agent_tools.runtime.attachments import DELIVER_ARTIFACT_TOOL, LIST_ATTACHMENTS_TOOL
from muad_agent_tools.shared.attachments import (
    ATTACHMENT_NOT_FOUND,
    ATTACHMENT_SCOPE_INVALID,
    READ_ATTACHMENT_TOOL,
    AttachmentToolError,
)
from muad_agent_worker.application.task_message_outbox import enqueue_task_message_outbox
from muad_agent_worker.infrastructure.models.task import DeliveryRoute, TaskExecution, TaskMessageOutbox
from muad_common import process_settings
from muad_contracts import (
    DeliveryPart,
    DeliveryRequest,
    DeliveryResponse,
    DeliveryRouteInput,
    MessageDeliveryEnqueueRequest,
    delivery_target_key,
)
from muad_message_delivery import execution_final_key
from pydantic import JsonValue

from tests.sql_capture import capture_sql

from .conftest import TenantContext

pytestmark = pytest.mark.integration


@pytest.fixture
def artifact_root(tmp_path: Path) -> Path:
    root = tmp_path / "artifacts"
    root.mkdir()
    return root


async def _seed_execution(
    tenant: TenantContext, *, agent_id: uuid.UUID | None = None,
    actor_user_id: uuid.UUID | None = None, deleted: bool = False,
    parent_id: uuid.UUID | None = None, source_run_id: uuid.UUID | None = None,
) -> uuid.UUID:
    execution_id = uuid.uuid4()
    async with get_session_factory()() as session:
        await session.execute(
            sa.text(
                "INSERT INTO task.task_execution"
                " (id, parent_id, source_run_id, tenant_id, agent_id, actor_user_id, trigger_type,"
                "  status, attempt, input_json, execution_snapshot_json, snapshot_hash,"
                "  idempotency_key, is_deleted)"
                " VALUES (:id, :parent_id, :source_run_id, :tenant_id, :agent_id, :actor_user_id,"
                "  :trigger_type, 'COMPLETED', 1, '{}'::jsonb, '{}'::jsonb, :snapshot_hash,"
                "  :idempotency_key, :is_deleted)"
            ),
            {
                "id": execution_id,
                "parent_id": parent_id,
                "source_run_id": source_run_id,
                "trigger_type": "IMMEDIATE" if source_run_id or parent_id else "SCHEDULED",
                "tenant_id": tenant.tenant_id,
                "agent_id": agent_id or tenant.agent_id,
                "actor_user_id": actor_user_id or tenant.platform_user_id,
                "snapshot_hash": "sha256:" + "e" * 64,
                "idempotency_key": f"exec-{execution_id}",
                "is_deleted": deleted,
            },
        )
        await session.commit()
    return execution_id


async def _seed_task_artifact(
    tenant: TenantContext,
    root: Path,
    execution_id: uuid.UUID,
    *,
    agent_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    filename: str = "report.txt",
    data: bytes = b"hello",
) -> uuid.UUID:
    artifact_id = uuid.uuid4()
    storage_key = f"tasks/{tenant.tenant_id}/{execution_id}/{artifact_id}/v1"
    (root / storage_key).parent.mkdir(parents=True, exist_ok=True)
    (root / storage_key).write_bytes(data)
    async with get_session_factory()() as session:
        session.add(
            Artifact(
                id=artifact_id,
                tenant_id=tenant.tenant_id,
                run_id=None,
                task_id=execution_id,
                conversation_id=None,
                agent_id=agent_id if agent_id is not None else tenant.agent_id,
                user_id=user_id if user_id is not None else tenant.platform_user_id,
                artifact_type="OUTPUT",
                storage_key=storage_key,
                media_type="text/plain",
                size=len(data),
                checksum="sha256:" + "a" * 64,
                metadata_json={"kind": "DOCUMENT", "filename": filename, "source": "task", "attempt": 1},
            )
        )
        await session.commit()
    return artifact_id


def _tool_set(
    tenant: TenantContext,
    root: Path,
    *,
    run_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    agent_id: uuid.UUID | None = None,
    route: DeliveryRouteInput | None = None,
    client: GatewayDeliveryClient | None = None,
) -> AttachmentToolSet:
    return AttachmentToolSet(
        session_factory=get_session_factory,
        artifact_root=str(root),
        tenant_id=tenant.tenant_id,
        run_id=run_id or uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        user_id=user_id or tenant.platform_user_id,
        agent_id=agent_id or tenant.agent_id,
        has_delivery_route=route is not None,
        delivery_route=route,
        delivery_client=client,
    )


async def _call(tool_set: AttachmentToolSet, name: str, arguments: dict[str, Any]) -> str:
    registry = ToolRegistry()
    tool_set.register(registry)
    definition = registry.get(name)
    assert definition.handler is not None
    result = await definition.handler(
        arguments,
        call=ToolCall(call_id="call-1", name=name, arguments=arguments),
    )
    return result.content


async def test_task_artifact_is_listed_read_and_owner_scoped(
    tenant: TenantContext, artifact_root: Path
) -> None:
    execution_id = await _seed_execution(tenant)
    artifact_id = await _seed_task_artifact(tenant, artifact_root, execution_id)
    tool_set = _tool_set(tenant, artifact_root)

    listed = await _call(tool_set, LIST_ATTACHMENTS_TOOL, {"scope": "agent"})
    assert str(artifact_id) in listed
    assert "report.txt" in listed

    read_back = await _call(
        tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)}
    )
    assert "hello" in read_back


async def test_task_scope_lists_only_the_requested_execution(
    tenant: TenantContext, artifact_root: Path
) -> None:
    """用户点名某次定时/后台执行时，列出的只能是这次执行的产物。"""
    wanted_execution = await _seed_execution(tenant)
    wanted_id = await _seed_task_artifact(
        tenant, artifact_root, wanted_execution, filename="wanted.xlsx"
    )
    other_execution = await _seed_execution(tenant)
    other_id = await _seed_task_artifact(
        tenant, artifact_root, other_execution, filename="other.txt"
    )
    tool_set = _tool_set(tenant, artifact_root)

    listed = await _call(
        tool_set,
        LIST_ATTACHMENTS_TOOL,
        {"scope": "task", "task_id": str(wanted_execution), "direction": "outbound"},
    )

    assert "scope=task" in listed
    assert str(wanted_id) in listed
    assert "wanted.xlsx" in listed
    assert str(other_id) not in listed
    assert "other.txt" not in listed


async def test_task_scope_includes_direct_child_outputs(
    tenant: TenantContext, artifact_root: Path
) -> None:
    """BATCH 父任务点名时，直接子任务的产物也在范围内。"""
    parent = await _seed_execution(tenant)
    child = await _seed_execution(tenant, parent_id=parent)
    child_id = await _seed_task_artifact(
        tenant, artifact_root, child, filename="report-华东.csv"
    )
    tool_set = _tool_set(tenant, artifact_root)

    listed = await _call(
        tool_set,
        LIST_ATTACHMENTS_TOOL,
        {"scope": "task", "task_id": str(parent), "direction": "outbound"},
    )

    assert str(child_id) in listed
    assert "report-华东.csv" in listed


async def _seed_delivered_output(
    tenant: TenantContext, execution_id: uuid.UUID, artifact_id: uuid.UUID, route: DeliveryRouteInput
) -> None:
    async with get_session_factory()() as session:
        artifact = await session.get(Artifact, artifact_id)
        assert artifact is not None
        session.add(
            MessageDelivery(
                platform_user_id=tenant.platform_user_id,
                agent_id=tenant.agent_id,
                tenant_id=tenant.tenant_id,
                owner_type="TASK",
                owner_id=execution_id,
                message_key=f"execution:{execution_id}:final",
                kind="TASK_RESULT",
                target_key=delivery_target_key(route),
                route_json=route.model_dump(mode="json"),
                payload_json={
                    "text": "done",
                    "attachments": [attachment_ref(artifact).model_dump(mode="json")],
                },
                status="DELIVERED",
                attempt_count=1,
                delivered_at=datetime.now(UTC),
            )
        )
        await session.commit()


async def test_task_output_already_delivered_is_not_sent_again(
    tenant: TenantContext, artifact_root: Path
) -> None:
    """任务投递链已交付的产物，模型再调 deliver_artifact 时默认不重复发送。"""
    execution_id = await _seed_execution(tenant)
    artifact_id = await _seed_task_artifact(
        tenant, artifact_root, execution_id, filename="report-华东.csv"
    )
    route = DeliveryRouteInput(
        channel="WECOM", bot_id="bot-1", external_user_id="ext-1"
    )
    await _seed_delivered_output(tenant, execution_id, artifact_id, route)
    requests: list[httpx.Request] = []

    def deliver(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        data = DeliveryResponse(accepted=True, delivered=True, deduplicated=False, outcome="DELIVERED")
        return httpx.Response(200, json={"code": "0", "data": data.model_dump(mode="json")})

    async with httpx.AsyncClient(transport=httpx.MockTransport(deliver)) as transport:
        client = GatewayDeliveryClient("http://gateway.test", client=transport)
        tool_set = _tool_set(tenant, artifact_root, route=route, client=client)

        result = await _call(
            tool_set, DELIVER_ARTIFACT_TOOL, {"artifact_id": str(artifact_id)}
        )

        assert "未重复发送" in result
        assert requests == []

        await _call(
            tool_set,
            DELIVER_ARTIFACT_TOOL,
            {"artifact_id": str(artifact_id), "force": True},
        )
    assert len(requests) == 1


_ROUTE = DeliveryRouteInput(channel="WECOM", bot_id="bot-1", external_user_id="ext-1")
_LINK = "https://files.invalid/b"


async def _freeze_task_result(
    tenant: TenantContext, task_id: uuid.UUID, *, preparing: bool = False,
) -> MessageDeliveryEnqueueRequest:
    """Commit the Worker transaction, leaving its Runtime handoff for the test."""
    async with get_session_factory()() as session, session.begin():
        task = await session.get(TaskExecution, task_id)
        assert task is not None
        route = DeliveryRoute(
            id=uuid.uuid4(), tenant_id=tenant.tenant_id, platform_user_id=tenant.platform_user_id,
            channel=_ROUTE.channel, bot_id=_ROUTE.bot_id, external_user_id=_ROUTE.external_user_id,
            route_json=_ROUTE.model_dump(mode="json"), route_hash=delivery_target_key(_ROUTE),
        )
        session.add(route)
        await session.flush()
        task.immediate_route_id = route.id
        assert await enqueue_task_message_outbox(
            session, task, datetime.now(UTC), result={"total": 1} if preparing else {"text": "done"},
        )
        out = await session.scalar(sa.select(TaskMessageOutbox).where(
            TaskMessageOutbox.tenant_id == tenant.tenant_id, TaskMessageOutbox.task_id == task_id,
        ))
        assert out and out.status == ("PREPARING" if preparing else "PENDING")
        return MessageDeliveryEnqueueRequest.model_validate({
            "tenant_id": tenant.tenant_id, "owner_type": "TASK", "owner_id": task_id,
            "message_key": out.message_key, "kind": out.kind, "target_key": out.target_key,
            "route": out.route_json, "payload": out.payload_json,
        })


async def _handoff_task_result(request: MessageDeliveryEnqueueRequest, client: GatewayDeliveryClient) -> None:
    async with get_session_factory()() as session, session.begin():
        receipt = await enqueue_task_message_delivery(session, tenant_id=request.tenant_id, request=request)
        assert receipt.status == "PENDING" and not receipt.duplicate
    pump = MessageDeliveryPump(
        get_session_factory,
        MessageDeliveryService(get_session_factory, delivery_policy_from_settings(None)),
        GatewayMessageDeliverySender(client),
        DeliveryPumpPolicy.from_settings(process_settings()),
    )
    try:
        assert await pump.run_once() == 1
        await pump.drain()
    finally:
        await pump.close()


@pytest.mark.parametrize("child", [False, True])
async def test_frozen_task_result_blocks_run_delivery_until_handoff(
    tenant: TenantContext, artifact_root: Path, child: bool,
) -> None:
    run_id = uuid.uuid4()
    parent = await _seed_execution(tenant, source_run_id=run_id)
    owner = await _seed_execution(tenant, parent_id=parent) if child else parent
    file_id = await _seed_task_artifact(tenant, artifact_root, owner)
    request = await _freeze_task_result(tenant, parent)
    requests: list[DeliveryRequest] = []

    def deliver(req: httpx.Request) -> httpx.Response:
        requests.append(DeliveryRequest.model_validate_json(req.content))
        response = DeliveryResponse(
            accepted=True, delivered=True, deduplicated=False, outcome="DELIVERED",
            parts=[DeliveryPart(kind="TEXT", status="DELIVERED", ordinal=0),
                   DeliveryPart(kind="ATTACHMENT", status="DELIVERED", ordinal=1)],
        )
        return httpx.Response(200, json={"code": "0", "data": response.model_dump(mode="json")})

    async with httpx.AsyncClient(transport=httpx.MockTransport(deliver)) as transport:
        client = GatewayDeliveryClient("http://gateway.test", client=transport)
        tools = _tool_set(tenant, artifact_root, route=_ROUTE, client=client, run_id=run_id)
        for force in (False, True):
            arguments = {"artifact_id": str(file_id), "force": force}
            with capture_sql(get_engine()) as sql:
                result = await _call(tools, DELIVER_ARTIFACT_TOOL, arguments)
            assert "暂时未知" in result and len(sql) == 1 and "message_outbox" in sql[0]
        assert not requests
        await _handoff_task_result(request, client)
        for force in (False, True):
            arguments = {"artifact_id": str(file_id), "force": force}
            assert "未重复发送" in await _call(tools, DELIVER_ARTIFACT_TOOL, arguments)
        [sent] = requests
        assert sent.delivery_key == execution_final_key(parent) and sent.artifact_ids == [file_id]


async def test_preparing_result_only_fences_its_own_version_and_target(
    tenant: TenantContext, artifact_root: Path,
) -> None:
    parent = await _seed_execution(tenant)
    child = await _seed_execution(tenant, parent_id=parent)
    first = await _seed_task_artifact(tenant, artifact_root, child)
    await _freeze_task_result(tenant, parent, preparing=True)
    second = await _seed_task_artifact(tenant, artifact_root, child)
    async with get_session_factory()() as session, session.begin():
        old, new = await session.get(Artifact, first), await session.get(Artifact, second)
        assert old and new
        new.logical_file_id, new.version = old.logical_file_id, old.version + 1
    tools = _tool_set(tenant, artifact_root, route=_ROUTE)
    assert "暂时未知" in await _call(tools, DELIVER_ARTIFACT_TOOL, {"artifact_id": str(first)})
    assert (await tools._delivery_input(second))[1] is None
    other = _ROUTE.model_copy(update={"external_conversation_id": "another"})
    other_tools = _tool_set(tenant, artifact_root, route=other)
    assert (await other_tools._delivery_input(first))[1] is None


@pytest.mark.parametrize("change", ["tenant", "route", "task", "actor", "attempt", "deleted", "failed"])
async def test_unrelated_outbox_does_not_block_explicit_delivery(
    tenant: TenantContext, artifact_root: Path, change: str,
) -> None:
    parent = await _seed_execution(tenant)
    child = await _seed_execution(tenant, parent_id=parent)
    file_id = await _seed_task_artifact(tenant, artifact_root, child)
    await _freeze_task_result(tenant, parent)
    async with get_session_factory()() as session, session.begin():
        out = await session.scalar(sa.select(TaskMessageOutbox).where(
            TaskMessageOutbox.tenant_id == tenant.tenant_id, TaskMessageOutbox.task_id == parent,
        ))
        assert out is not None
        if change == "tenant":
            out.tenant_id = "other"
        elif change == "route":
            out.route_json = {**out.route_json, "external_user_id": "other"}
        elif change == "task":
            out.task_id = await _seed_execution(tenant)
        elif change == "actor":
            task = await session.get(TaskExecution, parent)
            assert task
            task.actor_user_id = uuid.uuid4()
        elif change == "attempt":
            task = await session.get(TaskExecution, child)
            assert task
            task.attempt += 1
        elif change == "deleted":
            out.is_deleted = True
        else:
            out.status = "FAILED"
    tools = _tool_set(tenant, artifact_root, route=_ROUTE)
    assert (await tools._delivery_input(file_id))[1] is None


async def _enqueue_batch(
    tenant: TenantContext, root: Path, parent: uuid.UUID,
) -> tuple[uuid.UUID, uuid.UUID]:
    child = await _seed_execution(tenant, parent_id=parent)
    first = await _seed_task_artifact(tenant, root, child, filename="a.txt")
    second = await _seed_task_artifact(tenant, root, child, filename="b.txt", data=b"second")
    async with get_session_factory()() as session, session.begin():
        outputs = (await session.scalars(sa.select(Artifact).where(
            Artifact.tenant_id == tenant.tenant_id, Artifact.task_id == child,
        ))).all()
        refs = {artifact.id: attachment_ref(artifact) for artifact in outputs}
        await enqueue_message_delivery(
            session, tenant_id=tenant.tenant_id, owner_type="TASK", owner_id=parent,
            message_key=execution_final_key(parent), kind="TASK_RESULT", route=_ROUTE,
            payload=MessageDeliveryPayload(text="done", attachments=(refs[first], refs[second])),
            agent_id=tenant.agent_id, platform_user_id=tenant.platform_user_id,
        )
    return first, second


async def _ack_batch(
    tenant: TenantContext, parent: uuid.UUID, *, status: str = "DEGRADED",
    last: str = "DELIVERED", ordinal: int = 2,
) -> None:
    service = MessageDeliveryService(get_session_factory, delivery_policy_from_settings(None))
    attempt = uuid.uuid4()
    lease = await service.reserve(
        tenant_id=tenant.tenant_id, message_key=execution_final_key(parent),
        target_key=delivery_target_key(_ROUTE), attempt_id=attempt,
    )
    result: dict[str, JsonValue] = {
        "parts": [
            {"kind": "TEXT", "status": "DEGRADED", "ordinal": 0, "reason_code": "REPLY_REF_EXPIRED"},
            {"kind": "ATTACHMENT", "status": "DELIVERED", "ordinal": 1},
            {"kind": "ATTACHMENT", "status": last, "ordinal": ordinal},
        ],
        "fallback_url": _LINK if last == "DEGRADED" else None,
    }
    await service.ack(
        tenant_id=tenant.tenant_id, delivery_id=lease.delivery_id, message_key=lease.message_key,
        target_key=lease.target_key, attempt_id=attempt, epoch=lease.lease_epoch,
        outcome=status, result=result,
    )


async def test_parent_body_degradation_does_not_resend_direct_child_outputs(
    tenant: TenantContext, artifact_root: Path,
) -> None:
    run_id = uuid.uuid4()
    parent = await _seed_execution(tenant, source_run_id=run_id)
    first, second = await _enqueue_batch(tenant, artifact_root, parent)
    requests: list[httpx.Request] = []

    def deliver(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        response = DeliveryResponse(
            accepted=True, delivered=True, deduplicated=False, outcome="DELIVERED",
            parts=[DeliveryPart(kind="ATTACHMENT", status="DELIVERED", ordinal=1)],
        )
        return httpx.Response(200, json={"code": "0", "data": response.model_dump(mode="json")})

    async with httpx.AsyncClient(transport=httpx.MockTransport(deliver)) as transport:
        client = GatewayDeliveryClient("http://gateway.test", client=transport)
        tools = _tool_set(tenant, artifact_root, route=_ROUTE, client=client, run_id=run_id)
        row, pending = await tools._delivery_input(second)
        assert pending and pending.message and pending.message.status == "PENDING"
        await _ack_batch(tenant, parent)
        waited = await tools.deliver_registered(row, prior=pending, force=True)
        assert "未重复发送" in waited.text
        for artifact_id in (second, first):
            arguments = {"artifact_id": str(artifact_id), "force": True}
            with capture_sql(get_engine()) as statements:
                text = await _call(tools, DELIVER_ARTIFACT_TOOL, arguments)
            assert len(statements) == 1 and "message_delivery" in statements[0]
            assert "未重复发送" in text
        assert not requests
        follow_up = _tool_set(tenant, artifact_root, route=_ROUTE, client=client)
        assert "未重复发送" in await _call(follow_up, DELIVER_ARTIFACT_TOOL, {"artifact_id": str(first)})
        forced = {"artifact_id": str(first), "force": True}
        await _call(follow_up, DELIVER_ARTIFACT_TOOL, forced)
        assert "未重复发送" in await _call(follow_up, DELIVER_ARTIFACT_TOOL, forced)
        assert len(requests) == 1


@pytest.mark.parametrize(("overall", "last", "expected"), [
    ("DEGRADED", "DEGRADED", _LINK), ("FAILED", "FAILED", "交付失败"),
])
async def test_child_only_uses_its_own_part_result(
    tenant: TenantContext, artifact_root: Path, overall: str, last: str, expected: str,
) -> None:
    parent = await _seed_execution(tenant)
    first, second = await _enqueue_batch(tenant, artifact_root, parent)
    await _ack_batch(tenant, parent, status=overall, last=last)
    tools = _tool_set(tenant, artifact_root, route=_ROUTE)
    first_text = await _call(tools, DELIVER_ARTIFACT_TOOL, {"artifact_id": str(first)})
    assert "未重复发送" in first_text and _LINK not in first_text
    assert expected in await _call(tools, DELIVER_ARTIFACT_TOOL, {"artifact_id": str(second)})


@pytest.mark.parametrize("problem", ["unknown", "ordinal", "owner", "deleted", "attempt", "version"])
async def test_unverified_parent_receipt_fences_force(
    tenant: TenantContext, artifact_root: Path, problem: str,
) -> None:
    parent = await _seed_execution(
        tenant, actor_user_id=uuid.uuid4() if problem == "owner" else None, deleted=problem == "deleted",
    )
    first, _ = await _enqueue_batch(tenant, artifact_root, parent)
    await _ack_batch(
        tenant, parent, status="UNKNOWN" if problem == "unknown" else "DEGRADED",
        ordinal=1 if problem == "ordinal" else 2,
    )
    if problem in {"attempt", "version"}:
        async with get_session_factory()() as session, session.begin():
            artifact = await session.get(Artifact, first)
            assert artifact is not None
            if problem == "attempt":
                artifact.metadata_json = {**artifact.metadata_json, "attempt": 2}
            else:
                artifact.version += 1
    tools = _tool_set(tenant, artifact_root, route=_ROUTE)
    with capture_sql(get_engine()) as statements:
        text = await _call(tools, DELIVER_ARTIFACT_TOOL, {"artifact_id": str(first), "force": True})
    assert "暂时未知" in text and len(statements) == 1


async def test_task_scope_requires_a_valid_task_id(
    tenant: TenantContext, artifact_root: Path
) -> None:
    tool_set = _tool_set(tenant, artifact_root)

    with pytest.raises(AttachmentToolError) as missing:
        await _call(tool_set, LIST_ATTACHMENTS_TOOL, {"scope": "task"})
    assert missing.value.code == ATTACHMENT_SCOPE_INVALID

    with pytest.raises(AttachmentToolError) as malformed:
        await _call(
            tool_set, LIST_ATTACHMENTS_TOOL, {"scope": "task", "task_id": "not-a-uuid"}
        )
    assert malformed.value.code == ATTACHMENT_SCOPE_INVALID

    with pytest.raises(AttachmentToolError) as wrong_scope:
        await _call(
            tool_set,
            LIST_ATTACHMENTS_TOOL,
            {"scope": "agent", "task_id": str(uuid.uuid4())},
        )
    assert wrong_scope.value.code == ATTACHMENT_SCOPE_INVALID


async def test_task_artifact_rejects_other_user_and_agent(
    tenant: TenantContext, artifact_root: Path
) -> None:
    execution_id = await _seed_execution(tenant)
    artifact_id = await _seed_task_artifact(tenant, artifact_root, execution_id)

    other_user = _tool_set(tenant, artifact_root, user_id=uuid.uuid4())
    with pytest.raises(AttachmentToolError) as user_exc:
        await _call(other_user, READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)})
    assert user_exc.value.code == ATTACHMENT_NOT_FOUND
    assert str(artifact_id) not in await _call(
        other_user, LIST_ATTACHMENTS_TOOL, {"scope": "agent"}
    )
    assert str(artifact_id) not in await _call(
        other_user,
        LIST_ATTACHMENTS_TOOL,
        {"scope": "task", "task_id": str(execution_id)},
    )

    other_agent = _tool_set(tenant, artifact_root, agent_id=uuid.uuid4())
    with pytest.raises(AttachmentToolError) as agent_exc:
        await _call(other_agent, READ_ATTACHMENT_TOOL, {"artifact_id": str(artifact_id)})
    assert agent_exc.value.code == ATTACHMENT_NOT_FOUND
    assert str(artifact_id) not in await _call(
        other_agent,
        LIST_ATTACHMENTS_TOOL,
        {"scope": "task", "task_id": str(execution_id)},
    )


async def test_deleted_task_or_missing_owner_is_rejected(
    tenant: TenantContext, artifact_root: Path
) -> None:
    deleted_execution = await _seed_execution(tenant, deleted=True)
    deleted_artifact = await _seed_task_artifact(
        tenant, artifact_root, deleted_execution, filename="deleted.txt"
    )
    tool_set = _tool_set(tenant, artifact_root)
    with pytest.raises(AttachmentToolError) as deleted_exc:
        await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(deleted_artifact)})
    assert deleted_exc.value.code == ATTACHMENT_NOT_FOUND

    execution_id = await _seed_execution(tenant)
    orphan_artifact = await _seed_task_artifact(
        tenant, artifact_root, execution_id, agent_id=None, user_id=None, filename="orphan.txt"
    )
    # 显式写成 NULL，模拟历史空 owner 行；不能因为 user_id/agent_id 默认值被种子填充而误判。
    async with get_session_factory()() as session:
        await session.execute(
            sa.text(
                "UPDATE runtime.artifact SET agent_id = NULL, user_id = NULL WHERE id = :id"
            ),
            {"id": orphan_artifact},
        )
        await session.commit()
    with pytest.raises(AttachmentToolError) as orphan_exc:
        await _call(tool_set, READ_ATTACHMENT_TOOL, {"artifact_id": str(orphan_artifact)})
    assert orphan_exc.value.code == ATTACHMENT_NOT_FOUND
    assert str(orphan_artifact) not in await _call(
        tool_set, LIST_ATTACHMENTS_TOOL, {"scope": "agent"}
    )
    assert str(orphan_artifact) not in await _call(
        tool_set,
        LIST_ATTACHMENTS_TOOL,
        {"scope": "task", "task_id": str(execution_id)},
    )
