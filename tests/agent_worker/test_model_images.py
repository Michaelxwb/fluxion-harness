"""经 Worker 容量池和 Runtime 入口对照真实 HTTP 请求。"""

import asyncio
import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from agent_runtime.test_model_images import _part, _reply, _request
from muad_agent_core.agent import AgentPolicy, AgentRunner, AgentRunRequest
from muad_agent_core.model import ImagePart, ModelUnavailableError, OpenAICompatibleProvider
from muad_agent_core.model.model_images import conservative_input_estimate, image_call
from muad_agent_core.tools import ToolCall, ToolRegistry
from muad_agent_runtime.application.executor import _image_provider
from muad_agent_tools.shared.attachments import AttachmentReadTools, ResolvedAttachment
from muad_agent_worker.application.agentic.events import TaskEventSink
from muad_agent_worker.application.agentic.model import (
    CapacityModelPool,
    FrozenMember,
    ModelPoolError,
    ModelTarget,
)
from muad_agent_worker.application.execution_lease import ExecutionIdentity
from muad_agent_worker.infrastructure.console_credentials import ResolvedCredentials, ResolvedModelCredential
from muad_agent_worker.infrastructure.db import get_engine
from muad_agent_worker.infrastructure.models.task import TaskEvent
from muad_common import process_settings
from muad_contracts import TaskCapacityGrant, TaskCapacityRelease, TaskCapacitySelection
from sqlalchemy import event, select

from agent_worker.conftest import TenantContext
from agent_worker.test_task_event_group_boundaries import _running_task

pytestmark = pytest.mark.integration


def _pool(url: str, client: httpx.AsyncClient, capacity: AsyncMock) -> tuple[CapacityModelPool, ModelTarget]:
    deadline = datetime.now(UTC) + timedelta(minutes=1)
    member = FrozenMember(deployment_id=uuid4(), credential_id=uuid4(), revision=1)
    target = ModelTarget(uuid4(), "deepseek-flash", "OPENAI", {}, (member,))
    model = ResolvedModelCredential(
        target.model_id, member.deployment_id, member.credential_id, 1, uuid4(), None, "openai", url, "test"
    )
    credentials = AsyncMock()
    credentials.resolve.return_value = ResolvedCredentials(model, {})
    capacity.reserve.return_value = TaskCapacitySelection(
        reservation_id=uuid4(), epoch=1, lease_until=deadline, member_index=0,
    )
    capacity.settle.return_value = TaskCapacityRelease(
        reservation_id=capacity.reserve.return_value.reservation_id, state="SETTLED", released=True,
    )
    pool = CapacityModelPool(
        capacity=capacity,
        credentials=credentials,
        tenant_id="test",
        actor_user_id=uuid4(),
        execution_id=uuid4(),
        deadline_at=deadline,
        http_client=client,
    )
    return pool, target


@pytest.mark.parametrize("size", [(64, 8688), (5000, 64), (32, 32)])
async def test_both_hosts_send_same_bytes_and_charge_tiles(size: tuple[int, int]) -> None:
    received: list[bytes] = []
    server = await asyncio.start_server(lambda r, w: _reply(r, w, received), "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
    capacity = AsyncMock()
    part = _part(*size)
    request = _request(part)
    async with server, httpx.AsyncClient() as client:
        pool, target = _pool(url, client, capacity)
        worker = await pool.provider(target)
        inner = OpenAICompatibleProvider(base_url=url, model=target.model_name, api_key=None, client=client)
        runtime = _image_provider(inner, target.model_name, url)
        await runtime.complete(request)
        await worker.complete(request)
    assert len(received) == 2 and received[0] == received[1]
    assert request == _request(part)
    content = json.loads(received[0])["messages"][0]["content"]
    blocks = sum(item["type"] == "image_url" for item in content)
    assert blocks == (5 if size[1] == 8688 else 3 if size[0] == 5000 else 1)
    policy = process_settings().model_images.resolve(target.model_name)
    tokens = capacity.reserve.await_args.kwargs["request"].reserved_tokens
    markers = sum(len(item["text"].encode()) for item in content if item["type"] == "text") - len("read")
    assert tokens == conservative_input_estimate(request) + markers + blocks * policy.tokens_per_image
    assert capacity.settle.await_count == 1
    assert capacity.settle.await_args.kwargs["settlement"].outcome == "SUCCEEDED"


async def test_invalid_image_rejected_before_reserving_or_dispatching() -> None:
    capacity = AsyncMock()
    async with httpx.AsyncClient() as client:
        pool, target = _pool("https://example.invalid", client, capacity)
        worker = await pool.provider(target)
        with pytest.raises(ModelPoolError) as error:
            await worker.complete(_request(ImagePart("image/png", "invalid")))
        assert error.value.code == "MODEL_IMAGE_INVALID"
        capacity.reserve.assert_not_awaited()
        capacity.settle.assert_not_awaited()


async def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})


async def test_image_success_proof_survives_slow_settlement() -> None:
    capacity = AsyncMock()
    settled = asyncio.Event()

    async def slow_settle(**kwargs: object) -> TaskCapacityRelease:
        await asyncio.sleep(0.2)
        settled.set()
        return capacity.settle.return_value

    capacity.settle.side_effect = slow_settle
    async with httpx.AsyncClient(transport=httpx.MockTransport(_ok)) as client:
        pool, target = _pool("https://example.invalid", client, capacity)
        worker = await pool.provider(target)
        result = await worker.complete(replace(_request(_part(32, 32)), timeout_sec=0.12))
    assert result.content == "ok" and settled.is_set()
    capacity.settle.assert_awaited_once()
    assert capacity.settle.await_args.kwargs["settlement"].outcome == "SUCCEEDED"


@pytest.mark.parametrize("cancel", [True, False])
async def test_late_grant_returned_once_without_dispatch(cancel: bool) -> None:
    capacity = AsyncMock()
    entered, release = asyncio.Event(), asyncio.Event()

    async def reserve(**kwargs: object) -> TaskCapacityGrant:
        entered.set()
        await release.wait()
        return capacity.reserve.return_value

    capacity.reserve.side_effect = reserve
    dispatch = AsyncMock(side_effect=_ok)
    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
        pool, target = _pool("https://example.invalid", client, capacity)
        worker = await pool.provider(target)
        with image_call(timeout=5) as images:
            task = asyncio.create_task(worker.complete(_request(_part(32, 32))))
            try:
                await asyncio.wait_for(entered.wait(), timeout=4)
                if cancel:
                    task.cancel()
                else:
                    # Expire an in-flight reservation independently of image preprocessing time.
                    images.deadline = asyncio.get_running_loop().time()
                release.set()
                with pytest.raises(asyncio.CancelledError if cancel else ModelUnavailableError):
                    await task
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    dispatch.assert_not_awaited()
    capacity.settle.assert_awaited_once()
    assert capacity.settle.await_args.kwargs["settlement"].outcome == "NOT_SENT"


async def test_initial_credentials_obey_image_deadline() -> None:
    capacity = AsyncMock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_ok)) as client:
        pool, target = _pool("https://example.invalid", client, capacity)

        async def slow_credentials(**kwargs: object) -> ResolvedCredentials:
            await asyncio.sleep(0.2)
            return pool._credentials.resolve.return_value

        pool._credentials.resolve.side_effect = slow_credentials
        worker = await pool.provider(target)
        with pytest.raises(ModelUnavailableError, match="timed out"):
            await worker.complete(replace(_request(_part(32, 32)), timeout_sec=0.1))
    capacity.reserve.assert_awaited_once()
    capacity.settle.assert_awaited_once()
    assert capacity.settle.await_args.kwargs["settlement"].outcome == "NOT_SENT"


async def _run_image_request(
    tenant: TenantContext, identity: ExecutionIdentity, client: httpx.AsyncClient,
    capacity: AsyncMock, request: AgentRunRequest,
) -> None:
    pool, target = _pool("https://example.invalid", client, capacity)
    sink = TaskEventSink(
        tenant.session_factory, identity=identity,
        model=target, deadline_at=capacity.reserve.return_value.lease_until,
    )
    runner = AgentRunner(provider=await pool.provider(target), registry=ToolRegistry())
    await runner.run(
        request, on_model_started=sink.on_model_started, on_model_completed=sink.on_model_completed
    )
    await sink.flush()


async def test_view_image_burst_writes_one_event_pair_per_request(
    tenant: TenantContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MODEL_IMAGES", '{"concurrency":1}')
    part = _part(64, 8688)
    data = base64.b64decode(part.data_base64)
    attachment = ResolvedAttachment("art", part.media_type, "test.png", data, kind="IMAGE")
    resolve = AsyncMock(return_value=attachment)
    result = await AttachmentReadTools(resolve).view_image(
        {"artifact_id": "art"}, call=ToolCall(call_id="read", name="view_image")
    )
    request = AgentRunRequest(
        model_id="deepseek-flash", instructions="read", messages=result.follow_ups,
        policy=AgentPolicy(max_model_retries=0),
    )
    tasks = [await _running_task(tenant) for _ in range(8)]
    capacity = AsyncMock()
    dispatch = AsyncMock(side_effect=_ok)

    selects = 0

    def count(_conn: object, _cursor: object, sql: str, *_: object) -> None:
        nonlocal selects
        if sql.startswith("SELECT") and "task.task_" in sql:
            selects += 1

    engine = get_engine().sync_engine
    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
        event.listen(engine, "before_cursor_execute", count)
        try:
            await asyncio.gather(*(
                _run_image_request(tenant, ExecutionIdentity.from_task(task), client, capacity, request)
                for task in tasks
            ))
        finally:
            event.remove(engine, "before_cursor_execute", count)
    assert 0 < selects <= 4 * len(tasks)
    resolve.assert_awaited_once()
    assert dispatch.await_count == capacity.reserve.await_count == capacity.settle.await_count == len(tasks)
    for call in dispatch.await_args_list:
        assert call.args[0].content.count(b"data:image/png;base64,") == 5
    async with tenant.session_factory() as session:
        rows = await session.scalars(
            select(TaskEvent).where(TaskEvent.tenant_id == tenant.tenant_id).order_by(TaskEvent.seq)
        )
        states: dict[UUID, list[str]] = {}
        for row in rows:
            states.setdefault(row.entity_id, []).append(row.payload_json["state"])
    assert states == {task.id: ["STARTED", "COMPLETED"] for task in tasks}


@pytest.mark.parametrize("fault", ["grant", "reused", "rejection", "success", "invalid", "server"])
async def test_uncertain_model_attempt_cannot_restart_or_release_as_not_sent(fault: str) -> None:
    from muad_agent_core.model.errors import ModelOutcomeUnknown
    from muad_agent_worker.infrastructure.task_capacity_client import TaskCapacityError

    capacity = AsyncMock()
    dispatch = AsyncMock(side_effect=_ok)
    if fault in ("grant", "reused"):
        capacity.reserve.side_effect = TaskCapacityError(fault)
    elif fault in ("success", "rejection"):
        capacity.settle.side_effect = TaskCapacityError("unconfirmed")
        if fault == "rejection":
            dispatch.side_effect = None
            dispatch.return_value = httpx.Response(429)
    else:
        dispatch.side_effect = None
        dispatch.return_value = httpx.Response(500 if fault == "server" else 200, content=b"invalid")
    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
        pool, target = _pool("https://example.invalid", client, capacity)
        runner = AgentRunner(provider=await pool.provider(target), registry=ToolRegistry())
        with pytest.raises(ModelOutcomeUnknown):
            await runner.run(AgentRunRequest(
                model_id=target.model_name, instructions="reply", policy=AgentPolicy(max_model_retries=2),
            ))
    capacity.reserve.assert_awaited_once()
    expected = int(fault not in ("grant", "reused"))
    assert dispatch.await_count == capacity.settle.await_count == expected
    if expected:
        settlement = capacity.settle.await_args.kwargs["settlement"]
        assert settlement.outcome == {"rejection": "FAILED", "success": "SUCCEEDED"}.get(fault, "UNKNOWN")


def test_worker_reserves_complete_input_including_history_arguments() -> None:
    from muad_agent_core.model import ModelMessage, ModelRequest, ModelRole, ModelToolCall
    from muad_agent_core.tools import ToolDefinition, ToolEffect
    from muad_agent_runtime.application.context_settings import PoolExecutionPolicy
    from muad_agent_runtime.application.executor import reserved_tokens_for
    from muad_agent_worker.application.agentic.model import reserved_tokens

    schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    tools = tuple(
        ToolDefinition(f"tool_{i}", "Search records with a short query string.", schema, ToolEffect.READ)
        for i in range(21)
    )
    messages = (ModelMessage(ModelRole.USER, "hello world!"),)
    call = ModelToolCall("p", "tool_0", {"q": "x" * 1540})
    history = (*messages, ModelMessage(ModelRole.ASSISTANT, "", tool_calls=(call,)),
               ModelMessage(ModelRole.TOOL, "ok", tool_call_id="p"))
    request = ModelRequest("test", messages, max_tokens=512)
    policy = PoolExecutionPolicy(60, 1.0, 8, 1, 30, 1)
    for item, expected in (
        (request, 556), (replace(request, tools=tools), 3192),
        (replace(request, tools=tools, messages=history), 4814),
    ):
        assert reserved_tokens(item) == reserved_tokens_for(item, policy=policy) == expected


@pytest.mark.parametrize("reason", [
    "GROUP_BUSY", "GROUP_WINDOW", "REQUEST_TOO_LARGE", "KEY_BUSY", "WORKLOAD_SHARE",
    "UNKNOWN_BACKLOG", "CONTROL_BACKLOG", "CONTROL_UNAVAILABLE",
])
async def test_pool_denial_never_probes_credentials_or_redispatches(reason: str) -> None:
    from muad_agent_core.model.errors import ModelNotSentError, ModelOutcomeUnknown
    from muad_agent_worker.infrastructure.task_capacity_client import CapacityUnavailable
    from muad_contracts import CapacityReason

    capacity = AsyncMock()
    dispatch = AsyncMock(side_effect=_ok)
    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
        pool, target = _pool("https://example.invalid", client, capacity)
        capacity.reserve.side_effect = CapacityUnavailable("denied", capacity_reason=CapacityReason(reason))
        provider = await pool.provider(target)
        error = ModelOutcomeUnknown if reason == "CONTROL_UNAVAILABLE" else ModelNotSentError
        if reason == "REQUEST_TOO_LARGE":
            error = ModelPoolError
        with pytest.raises(error):
            await provider.complete(_request(_part(32, 32)))
        pool._credentials.resolve.assert_not_awaited()
        capacity.reserve.assert_awaited_once()
        assert capacity.settle.await_count == dispatch.await_count == 0


@pytest.mark.parametrize("fault", ["ok", "foreign", "drift"])
async def test_one_pool_grant_only_resolves_selected_member(fault: str) -> None:
    capacity = AsyncMock()
    dispatch = AsyncMock(side_effect=_ok)
    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
        pool, target = _pool("https://example.invalid", client, capacity)
        extra = tuple(
            FrozenMember(deployment_id=uuid4(), credential_id=uuid4(), revision=1) for _ in range(2)
        )
        target = replace(target, members=(*extra, *target.members))
        selection = capacity.reserve.return_value
        index = 3 if fault == "foreign" else 2
        capacity.reserve.return_value = selection.model_copy(update={"member_index": index})
        if fault == "drift":
            original = pool._credentials.resolve.return_value
            pool._credentials.resolve.return_value = replace(
                original, model=replace(original.model, credential_revision=2),
            )
        provider = await pool.provider(target)
        request = _request(_part(32, 32))
        if fault == "ok":
            assert (await provider.complete(request)).content == "ok"
        else:
            with pytest.raises(ModelPoolError):
                await provider.complete(request)
        capacity.reserve.assert_awaited_once()
        assert capacity.reserve.await_args.kwargs["request"].members == target.members
        assert pool._credentials.resolve.await_count == int(fault != "foreign")
        assert dispatch.await_count == int(fault == "ok")
        capacity.settle.assert_awaited_once()
        settlement = capacity.settle.await_args.kwargs["settlement"]
        assert settlement.outcome == ("SUCCEEDED" if fault == "ok" else "NOT_SENT")


async def test_deferred_same_target_keeps_one_started_event_and_checks_budget() -> None:
    from muad_agent_worker.infrastructure.task_capacity_client import CapacityUnavailable
    from muad_contracts import CapacityReason

    capacity, start, end = AsyncMock(), AsyncMock(), AsyncMock()
    dispatch = AsyncMock(side_effect=_ok)
    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
        pool, target = _pool("https://example.invalid", client, capacity)
        capacity.reserve.side_effect = [
            CapacityUnavailable("busy", capacity_reason=CapacityReason.KEY_BUSY),
            capacity.reserve.return_value,
        ]
        runner = AgentRunner(provider=await pool.provider(target), registry=ToolRegistry())
        await runner.run(
            AgentRunRequest(target.model_name, "reply", policy=AgentPolicy(max_model_retries=1)),
            on_model_started=start, on_model_completed=end,
        )
    start.assert_awaited_once()
    end.assert_awaited_once()
    pool._credentials.resolve.assert_awaited_once()
    assert capacity.reserve.await_count == 2 and dispatch.await_count == 1
    assert len({r.kwargs["request"].call_attempt_id for r in capacity.reserve.await_args_list}) == 1
