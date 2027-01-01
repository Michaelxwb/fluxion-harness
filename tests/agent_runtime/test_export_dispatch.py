"""An unconfirmed WeCom attachment must not block a new export to that recipient."""

from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from muad_agent_core.agent import AgentRunner, AgentRunRequest, AgentRunStatus
from muad_agent_core.agent.termination import FailureState
from muad_agent_core.model import ModelToolCall
from muad_agent_core.tools import ToolCall, ToolRegistry
from muad_agent_core.tools.outcome import tool_event_outcome
from muad_agent_runtime.application.attachments.output_service import OutputArtifactWriter, OutputScope
from muad_agent_runtime.application.attachments.tools import AttachmentToolSet
from muad_agent_runtime.application.execution_checkpoint import execution_checkpoint
from muad_agent_runtime.application.export_ports import (
    RuntimeArtifactWritePort,
    RuntimeDeliveryPort,
    RuntimeExecutionLookupPort,
)
from muad_agent_runtime.application.message_delivery import MessageDeliveryService
from muad_agent_runtime.application.message_delivery_pump import (
    GatewayMessageDeliverySender,
    MessageDeliveryPump,
)
from muad_agent_runtime.infrastructure.console_client import ConsoleExecutionExportClient
from muad_agent_runtime.infrastructure.db import SessionFactory
from muad_agent_runtime.infrastructure.gateway_delivery_client import GatewayDeliveryClient
from muad_agent_runtime.infrastructure.models.runtime import (
    CanonicalEvent,
    Conversation,
    MessageDelivery,
    RunRecord,
)
from muad_agent_tools.runtime.exports import ExecutionExportTool
from muad_contracts import DeliveryRequest, DeliveryRouteInput
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.async_tool_continuations import running_source
from tests.kernel_adapter_contract import ScriptedModelProvider, text_reply, tool_call_reply

from .http_server import serve_bound
from .test_message_delivery import _policy, _pump_policy

pytestmark = pytest.mark.integration


def _endpoints(sent: list[DeliveryRequest], exports: list[tuple[str, UUID]]) -> FastAPI:
    app = FastAPI()

    @app.get("/internal/runtime/{kind}/{target}/export")
    async def export(kind: str, target: UUID) -> Response:
        exports.append((kind, target))
        return Response(b'{"events":[]}', media_type="application/json", headers={
            "X-Export-Filename": "new.json", "X-Export-Truncated": "false", "X-Export-Complete": "true",
            "X-Export-Event-Count": "0", "X-Export-Omitted-Events": "0", "X-Export-Total-Events": "0",
        })

    def delivered(*, deduplicated: bool) -> JSONResponse:
        return JSONResponse({"code": "0", "data": {
            "accepted": True, "delivered": True, "deduplicated": deduplicated, "outcome": "DELIVERED",
            "parts": [{"kind": "ATTACHMENT", "ordinal": 1, "status": "DELIVERED"}],
        }})

    @app.post("/internal/deliveries/receipt")
    async def receipt(request: DeliveryRequest) -> Response:
        assert request.delivery_attempt_id == sent[0].delivery_attempt_id
        return delivered(deduplicated=True)

    @app.post("/internal/deliveries")
    async def send(request: DeliveryRequest) -> Response:
        sent.append(request)
        return Response(status_code=504) if len(sent) == 1 else delivered(deduplicated=False)

    return app


def _ports(
    factory: SessionFactory, run: RunRecord, root: Path, gateway: GatewayDeliveryClient,
) -> tuple[AttachmentToolSet, RuntimeArtifactWritePort]:
    scope = OutputScope(run.tenant_id, run.id, run.conversation_id, run.agent_id, run.user_id)
    attachments = AttachmentToolSet(
        session_factory=lambda: factory, artifact_root=root, tenant_id=run.tenant_id, run_id=run.id,
        conversation_id=run.conversation_id, agent_id=run.agent_id, user_id=run.user_id,
        delivery_route=DeliveryRouteInput(channel="WECOM", bot_id="bot", external_user_id="recipient"),
        has_delivery_route=True, delivery_client=gateway,
    )
    writer = OutputArtifactWriter(artifact_root=root, session_factory=lambda: factory, scope=scope)
    return attachments, RuntimeArtifactWritePort(writer)


async def _unconfirmed_delivery(
    factory: SessionFactory, run: RunRecord, root: Path, gateway: GatewayDeliveryClient, takeover: bool,
) -> tuple[str, str]:
    owner = run if takeover else RunRecord(
        id=uuid4(), tenant_id=run.tenant_id, conversation_id=run.conversation_id,
        user_id=run.user_id, agent_id=run.agent_id, status="COMPLETED",
        input_text="send", trace_id=uuid4().hex,
    )
    if not takeover:
        async with factory.begin() as session:
            session.add(owner)
    tools, writer = _ports(factory, owner, root, gateway)
    old = await writer.save(
        b"original", filename="old.txt", media_type="text/plain", kind="DOCUMENT", metadata={},
    )
    args = {"artifact_id": old.ref.artifact_id}
    call = ToolCall(call_id="old", name="deliver_artifact", arguments=args)
    result = await tools.deliver_artifact(args, call=call)
    assert not result.outcome.control.outcome_known
    key = f"run:{owner.id}:{old.ref.artifact_id}"
    scope = dict(tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=owner.id)
    async with factory.begin() as session:
        await session.execute(sa.update(Conversation).where(
            Conversation.id == run.conversation_id, Conversation.tenant_id == run.tenant_id,
        ).values(last_seq=3))
        session.add_all([
            CanonicalEvent(**scope, seq=1, event_type="ASSISTANT_TURN", payload_json={
                "tool_calls": [{"id": call.call_id, "name": call.name, "arguments": args}],
            }),
            CanonicalEvent(**scope, seq=2, event_type="TOOL_CALL_STARTED", payload_json={
                "tool_call_id": call.call_id, "name": call.name, "effect": "WRITE",
                "retry_safety": "IDEMPOTENT", "write_targets": [tools.delivery_resource],
                "write_operation_key": key,
            }),
            CanonicalEvent(**scope, seq=3, event_type="TOOL_CALL", payload_json={
                "state": "COMPLETED", "tool_call_id": call.call_id, "tool_name": call.name,
                "handler_entered": True,
                "outcome": tool_event_outcome(result.outcome).model_dump(mode="json"),
            }),
        ])
    return key, old.ref.artifact_id


async def _reconcile(factory: SessionFactory, gateway: GatewayDeliveryClient) -> None:
    pump = MessageDeliveryPump(
        lambda: factory, MessageDeliveryService(lambda: factory, _policy()),
        GatewayMessageDeliverySender(gateway), _pump_policy(),
    )
    try:
        assert await pump.run_once() == 0
        await pump.drain()
    finally:
        await pump.close()


@pytest.mark.parametrize("kind,late,takeover", [
    pytest.param("run", False, False, id="next-run-no-receipt"),
    pytest.param("task", True, False, id="next-run-late-receipt"),
    pytest.param("run", False, True, id="takeover"),
])
async def test_export_after_unconfirmed_delivery(
    async_tool_database: AsyncEngine, tmp_path: Path, kind: str, late: bool, takeover: bool,
) -> None:
    factory, _, _, run, identity = await running_source(async_tool_database)
    run.lease_owner = identity.owner
    run.execution_epoch = 2 if takeover else 1
    sent: list[DeliveryRequest] = []
    exports: list[tuple[str, UUID]] = []
    target = uuid4()
    async with serve_bound(_endpoints(sent, exports)) as url, httpx.AsyncClient(trust_env=False) as client:
        gateway = GatewayDeliveryClient(url, client=client)
        key, old_id = await _unconfirmed_delivery(factory, run, tmp_path, gateway, takeover)
        if late:
            await _reconcile(factory, gateway)
        tools, writer = _ports(factory, run, tmp_path, gateway)
        checkpoint, _, _ = await execution_checkpoint(factory, run)
        original = FailureState.from_payload(checkpoint.failure_state).unknown_write_operations
        assert original == {key: {tools.delivery_resource}}
        registry = ToolRegistry()
        ExecutionExportTool(
            tenant_id=run.tenant_id, conversation_id=run.conversation_id, current_run_id=run.id,
            locale="zh-CN", console=ConsoleExecutionExportClient(url, client=client),
            lookup=RuntimeExecutionLookupPort(lambda: factory),
            writer=writer, delivery=RuntimeDeliveryPort(tools),
        ).register(registry)
        call = ModelToolCall(id="new", name="export_execution_record", arguments={
            "kind": kind, "execution_id": str(target), "format": "json",
        })
        provider = ScriptedModelProvider([tool_call_reply(call), text_reply()])
        result = await AgentRunner(provider=provider, registry=registry).run(
            AgentRunRequest(model_id="test", instructions="export"), checkpoint=checkpoint,
        )
        assert exports == [(kind + "s", target)]
        assert result.status is AgentRunStatus.COMPLETED
        assert result.termination and result.termination.failure_state.unknown_write_operations == original
        if not late:
            args = {"artifact_id": old_id}
            check = ToolCall(call_id="check", name="deliver_artifact", arguments=args)
            replay = await tools.deliver_artifact(args, call=check)
            assert not replay.outcome.control.outcome_known

    assert len(sent) == 2 and sent[0].target_key == sent[1].target_key
    assert sent[0].delivery_key == key and sent[0].artifact_ids != sent[1].artifact_ids
    assert sent[1].message.artifact and sent[1].message.artifact.filename == "new.json"
    async with factory() as session:
        rows = await session.execute(sa.select(MessageDelivery.message_key, MessageDelivery.status).where(
            MessageDelivery.tenant_id == run.tenant_id,
        ))
        states = {key: status for key, status in rows}
    assert states == {key: "DELIVERED" if late else "UNKNOWN", sent[1].delivery_key: "DELIVERED"}
