"""[S-08/TASK-010] WebChat 走统一消息核心的 SYNC 受理，不重复 Console 解析。

不得 Mock 的真实边界：

- **真实 Gateway / Console / Runtime / Worker 子进程**（`gateway_stack`：真实 uvicorn 进程、
  真实 PostgreSQL/Redis、真实模型探针）。
- **真实 CHAT 身份**：Console 真实 Token 交换（PG `control.chat_access_token` →
  `control.chat_session`）产出 Cookie + 上下文，并把会话写入 Redis；网关从 Redis 读取主体。
- **Console resolve 计数**取自 Console 进程真实 `GET /metrics`
  （`console_api_requests_total{path="/internal/channel/chat-principal"}`）：Redis 命中后
  提交路径不得回源 Console（计数增量为 0）。
- **202 延迟**是真实 HTTP 往返采样（与受理 SLO 同口径 P95 ≤ 500ms）。

断言要点：

- 同一 message_id + 同一 Idempotency-Key 重试只建一个 Run（`runtime.run_submission` 一行、
  `runtime.run_record` 一行）；
- 202 回执带 `status`/`execution_status`（来自受理裁决，不再回读 Run）；
- 既有 API 封套/错误码不变（202 成功封套；同键异指纹 409 `IDEMPOTENCY_MISMATCH`）；
- 公开 SSE 断流后按已消费水位追尾，指定 Run 停止不会误停后续提问。
- 临时回环代理仅在真实服务已受理后丢弃响应，重试前后核对数据库中的回执、消息和文件。
- 同一 CHAT 会话撤权、恢复与无效登录分别核验。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import math
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing

import httpx
import pytest
from muad_common import SharedSettings
from muad_common.session_store import RedisSessionStore, hash_session_token
from muad_console_platform.application.chat_session_directory import ChatSessionDirectory
from muad_console_platform.infrastructure.repositories.agent_access_grant_repository import (
    AgentAccessGrantRepository,
)
from muad_contracts.webchat import (
    WebchatAttachment,
    WebchatContract,
    WebchatConversationCreated,
    WebchatEntryPage,
    WebchatMessageAccepted,
    WebchatMessagePage,
    WebchatMessageRequest,
    WebchatRunCancelResult,
    WebchatUpload,
)
from muad_contracts.webchat_events import WebchatTerminalEvent, decode_public_event_json
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from tests.acceptance.capacity.webchat_browser_seed import seed_task_result
from tests.acceptance.im_gateway.environment import GatewayStack

pytestmark = pytest.mark.integration

#: 受理 SLO：与 NFR-PERF-01 同口径（P95 ≤ 500ms）。
SUBMIT_P95_BUDGET_SEC = 0.5
#: 重试采样数：足够算 P95，又不把一条已经受理的消息拖成负载测试。
RETRY_SAMPLES = 20
WEB = "/api/v1/webchat"
CHAT_PRINCIPAL_PATH = "/internal/channel/chat-principal"


def _p95(samples: list[float]) -> float:
    ordered = sorted(samples)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[index]


def _counter_value(prometheus_text: str, *, path: str, status: str = "200") -> float:
    """从真实 `/metrics` 文本里取一条计数器样本；缺失即 0（还没有人调用过）。"""
    for line in prometheus_text.splitlines():
        if not line.startswith("console_api_requests_total{"):
            continue
        if f'path="{path}"' in line and f'status="{status}"' in line:
            return float(line.rsplit(" ", 1)[1])
    return 0.0


async def _chat_principal_calls(console_url: str) -> float:
    async with httpx.AsyncClient(base_url=console_url, timeout=10.0, trust_env=False) as console:
        response = await console.get("/metrics")
    assert response.status_code == 200, response.text
    return _counter_value(response.text, path=CHAT_PRINCIPAL_PATH)


@pytest.fixture
async def pg(gateway_stack: GatewayStack) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(SharedSettings().require_database_url())
    try:
        yield engine
    finally:
        await engine.dispose()


@asynccontextmanager
async def _window(stack: GatewayStack) -> AsyncIterator[httpx.AsyncClient]:
    """用真实 Token 交换独立浏览器登录态，退出时只清理本次写入的 Redis 会话。"""
    async with httpx.AsyncClient(base_url=stack.console_url, timeout=15, trust_env=False) as console:
        response = await console.post(f"{WEB}/auth/exchange", json={"token": stack.chat_token})
    assert response.status_code == 200
    cookie = response.cookies["muad_chat_session"]
    context = response.json()["data"]["session_id"]
    try:
        async with httpx.AsyncClient(
            base_url=stack.gateway_url,
            timeout=30,
            trust_env=False,
            cookies={"muad_chat_session": cookie},
            headers={"X-Chat-Context": context},
        ) as client:
            yield client
    finally:
        async with Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True) as redis:
            await RedisSessionStore(redis).delete(hash_session_token(cookie))


@pytest.fixture
async def chat(gateway_stack: GatewayStack) -> AsyncIterator[httpx.AsyncClient]:
    async with _window(gateway_stack) as client:
        yield client


def _data[T: WebchatContract](response: httpx.Response, model: type[T], status: int = 200) -> T:
    assert response.status_code == status, response.status_code
    payload = response.json()
    assert payload["code"] == "0", payload["code"]
    return model.model_validate(payload["data"])


def _denied(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status and response.json()["code"] == code
    assert "storage_key" not in response.text


def _entry(stack: GatewayStack) -> str:
    return f"{WEB}/entries/{stack.webchat_entry_id}"


def _create(client: httpx.AsyncClient, stack: GatewayStack) -> httpx.Request:
    return client.build_request(
        "POST",
        f"{_entry(stack)}/conversations",
        headers={"Idempotency-Key": f"conv-{uuid.uuid4().hex}"},
    )


def _question(conversation: uuid.UUID, content: str, *uploads: WebchatUpload) -> WebchatMessageRequest:
    return WebchatMessageRequest(
        conversation_id=conversation,
        message_id=f"msg-{uuid.uuid4().hex}",
        text=content,
        upload_ids=[item.upload_id for item in uploads],
    )


def _key(message: WebchatMessageRequest) -> str:
    return f"send::{message.message_id}"


def _send(client: httpx.AsyncClient, stack: GatewayStack, message: WebchatMessageRequest) -> httpx.Request:
    return client.build_request(
        "POST",
        f"{_entry(stack)}/messages",
        json=message.model_dump(mode="json"),
        headers={"Idempotency-Key": _key(message)},
    )


async def _submit(
    client: httpx.AsyncClient,
    stack: GatewayStack,
    message: WebchatMessageRequest,
    latencies: list[float] | None = None,
) -> WebchatMessageAccepted:
    started = time.perf_counter()
    response = await client.send(_send(client, stack, message))
    if latencies is not None:
        latencies.append(time.perf_counter() - started)
    result = _data(response, WebchatMessageAccepted, 202)
    assert result.conversation_id == message.conversation_id and result.execution_status.stage
    return result


async def _forward_without_reply(
    request: httpx.Request,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    expected: int,
) -> None:
    """只转发本测试生成的固定长度 POST。读到上游响应头后不向下游写入任何字节。"""
    assert request.url.host == "127.0.0.1" and request.url.port
    with closing(writer):
        head = await reader.readuntil(b"\r\n\r\n")
        body = await reader.readexactly(len(request.content))
        assert body == request.content
        upstream, target = await asyncio.open_connection(request.url.host, request.url.port)
        with closing(target):
            target.write(head + body)
            await target.drain()
            reply = await upstream.readuntil(b"\r\n\r\n")
            assert int(reply.split(b" ", 2)[1]) == expected


async def _lost(client: httpx.AsyncClient, request: httpx.Request, expected: int) -> None:
    incoming: asyncio.Queue[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = asyncio.Queue()

    async def through_proxy(port: int) -> None:
        with pytest.raises(httpx.RemoteProtocolError):
            await client.post(
                request.url.copy_with(port=port),
                headers=request.headers,
                content=request.content,
            )

    server = await asyncio.start_server(lambda r, w: incoming.put_nowait((r, w)), "127.0.0.1", 0)
    async with server, asyncio.timeout(30), asyncio.TaskGroup() as group:
        group.create_task(through_proxy(server.sockets[0].getsockname()[1]))
        reader, writer = await incoming.get()
        await _forward_without_reply(request, reader, writer, expected)


async def _stream(
    client: httpx.AsyncClient,
    run: uuid.UUID,
    *,
    after: int = 0,
    disconnect: bool = False,
    expected: str = "COMPLETED",
) -> int:
    """按公开帧的实际水位重连。允许过滤跳号，不允许重复消费。"""
    url = f"{WEB}/runs/{run}/events"
    cursor, wire_id, wire_type = after, -1, ""
    terminals: list[str] = []
    async with asyncio.timeout(60), client.stream("GET", url, params={"after_seq": after}) as response:
        assert response.status_code == 200
        async for line in response.aiter_lines():
            if line.startswith("id:"):
                wire_id = int(line[3:])
            elif line.startswith("event:"):
                wire_type = line[6:].strip()
            elif line.startswith("data:"):
                event = decode_public_event_json(line[5:])
                assert event is not None and event.run_id == run and event.type == wire_type
                assert event.seq == wire_id and event.seq > cursor and event.type != "run.error"
                cursor = event.seq
                if isinstance(event, WebchatTerminalEvent):
                    terminals.append(event.data.status)
                if disconnect:
                    assert not terminals
                    return cursor
    assert not disconnect and terminals == [expected]
    return cursor


async def _assert_run(
    pg: AsyncEngine,
    stack: GatewayStack,
    run: WebchatMessageAccepted,
    status: str = "COMPLETED",
) -> None:
    sql = text("""
        SELECT r.status, count(e.id) FILTER (WHERE e.event_type = 'USER_MESSAGE'),
               count(e.id) FILTER (WHERE e.event_type IN ('RUN_COMPLETED','RUN_FAILED'))
          FROM runtime.run_record r JOIN runtime.canonical_event e
            ON (e.tenant_id,e.run_id,e.conversation_id) = (r.tenant_id,r.id,r.conversation_id)
         WHERE r.tenant_id=:tenant AND r.id=:run AND r.conversation_id=:conversation
           AND r.user_id=:actor AND NOT r.is_deleted AND NOT e.is_deleted GROUP BY r.status
    """)
    async with pg.connect() as connection:
        row = (
            await connection.execute(
                sql,
                dict(
                    tenant=stack.tenant_id,
                    run=run.run_id,
                    conversation=run.conversation_id,
                    actor=stack.platform_user_id,
                ),
            )
        ).one()
    assert tuple(row) == (status, 1, 1)


async def test_s08_webchat_sync_admission_is_single_run_and_does_not_re_resolve(
    gateway_stack: GatewayStack,
    chat: httpx.AsyncClient,
    pg: AsyncEngine,
) -> None:
    stack = gateway_stack
    created = _data(await chat.send(_create(chat, stack)), WebchatConversationCreated, 201)
    message = _question(created.conversation_id, "请介绍一下你能提供的帮助。")
    baseline_calls = await _chat_principal_calls(stack.console_url)
    accepted = await _submit(chat, stack, message)
    assert accepted.status == "CREATED"
    latencies: list[float] = []
    for _ in range(RETRY_SAMPLES):
        replay = await _submit(chat, stack, message, latencies)
        assert replay.run_id == accepted.run_id
    assert await _chat_principal_calls(stack.console_url) == baseline_calls
    p95 = _p95(latencies)
    assert p95 <= SUBMIT_P95_BUDGET_SEC, f"202 P95={p95 * 1000:.1f}ms 超过 500ms"
    conflict = message.model_copy(update={"text": "换一个问题。"})
    _denied(await chat.send(_send(chat, stack, conflict)), 409, "IDEMPOTENCY_MISMATCH")
    await _stream(chat, accepted.run_id)
    await _assert_run(pg, stack, accepted)
    assert (await _receipt(pg, stack, message))[1] == accepted.run_id


async def _receipt(
    pg: AsyncEngine,
    stack: GatewayStack,
    message: WebchatMessageRequest,
) -> tuple[uuid.UUID, uuid.UUID, int]:
    """受理事务的首条用户消息与提交身份必须一一匹配；排除任何额外执行。"""
    sql = text("""
        SELECT s.id, s.run_id, s.first_seq, e.payload_json->>'message_id',
               (SELECT count(x.tenant_id) FROM runtime.run_submission x
                 WHERE x.tenant_id=s.tenant_id AND x.idempotency_key=s.idempotency_key AND NOT x.is_deleted),
               (SELECT count(r.tenant_id) FROM runtime.run_record r
                 WHERE r.tenant_id=s.tenant_id AND r.conversation_id=s.conversation_id AND NOT r.is_deleted)
          FROM runtime.run_submission s JOIN runtime.canonical_event e
            ON (e.tenant_id,e.conversation_id,e.run_id,e.submission_id,e.seq) =
               (s.tenant_id,s.conversation_id,s.run_id,s.id,s.first_seq)
         WHERE s.tenant_id=:tenant AND s.actor_user_id=:actor AND s.conversation_id=:conversation
           AND s.idempotency_key=:key AND s.endpoint='create-run' AND e.event_type='USER_MESSAGE'
           AND NOT s.is_deleted AND NOT e.is_deleted
    """)
    async with pg.connect() as conn:
        result = await conn.execute(
            sql,
            dict(
                tenant=stack.tenant_id,
                actor=stack.platform_user_id,
                conversation=message.conversation_id,
                key=_key(message),
            ),
        )
        submission, run, seq, external_id, submissions, runs = result.one()
    assert external_id == message.message_id and submissions == runs == 1
    return submission, run, seq


async def _lost_creation(client: httpx.AsyncClient, stack: GatewayStack, pg: AsyncEngine) -> uuid.UUID:
    request = _create(client, stack)
    await _lost(client, request, 201)
    sql = text("""
        SELECT s.id, c.id FROM runtime.run_submission s JOIN runtime.conversation c
          ON (c.tenant_id,c.user_id,c.id)=(s.tenant_id,s.actor_user_id,s.conversation_id)
          JOIN runtime.channel_conversation p ON (p.tenant_id,p.conversation_id)=(c.tenant_id,c.id)
         WHERE s.tenant_id=:tenant AND s.endpoint='create-conversation' AND s.idempotency_key=:key
           AND c.user_id=:actor AND c.agent_id=:agent AND c.channel_account_id=:entry
           AND NOT s.is_deleted AND NOT c.is_deleted AND NOT p.is_deleted
    """)
    params = dict(
        tenant=stack.tenant_id,
        actor=stack.platform_user_id,
        agent=stack.agent_id,
        entry=stack.webchat_entry_id,
        key=request.headers["Idempotency-Key"],
    )
    async with pg.connect() as conn:
        original = (await conn.execute(sql, params)).one()
    created = _data(await client.send(request), WebchatConversationCreated, 201)
    assert created.conversation_id == original[1] and created.entry_id == stack.webchat_entry_id
    async with pg.connect() as conn:
        assert (await conn.execute(sql, params)).one() == original
    return created.conversation_id


@asynccontextmanager
async def _staged(
    client: httpx.AsyncClient,
    stack: GatewayStack,
    pg: AsyncEngine,
) -> AsyncIterator[list[WebchatUpload]]:
    uploads: list[WebchatUpload] = []
    try:
        for filename, content in (("first.txt", b"hello"), ("second.txt", b"world")):
            response = await client.post(
                f"{_entry(stack)}/attachments",
                files={"file": (filename, content, "text/plain")},
            )
            upload = _data(response, WebchatUpload, 201)
            uploads.append(upload)
            assert upload.checksum == "sha256:" + hashlib.sha256(content).hexdigest()
        yield uploads
    finally:
        # gateway_stack 已按租户清理制品及关联行，暂存登记只删除本次上传的 ID。
        if uploads:
            async with pg.begin() as conn:
                await conn.execute(
                    text("""
                    DELETE FROM runtime.channel_upload WHERE tenant_id=:tenant AND user_id=:actor
                      AND entry_id=:entry AND id=ANY(CAST(:ids AS uuid[]))
                """),
                    dict(
                        tenant=stack.tenant_id,
                        actor=stack.platform_user_id,
                        entry=stack.webchat_entry_id,
                        ids=[item.upload_id for item in uploads],
                    ),
                )


async def _files(
    pg: AsyncEngine,
    stack: GatewayStack,
    run: uuid.UUID,
    uploads: list[WebchatUpload],
) -> dict[uuid.UUID, str]:
    sql = text("""
        SELECT a.id, a.metadata_json->>'upload_id', a.checksum
          FROM runtime.artifact a JOIN runtime.run_record r
            ON (r.tenant_id,r.id,r.conversation_id)=(a.tenant_id,a.run_id,a.conversation_id)
         WHERE r.tenant_id=:tenant AND r.user_id=:actor AND r.id=:run AND a.task_id IS NULL
           AND a.metadata_json ? 'upload_id' AND NOT a.is_deleted AND NOT r.is_deleted
    """)
    async with pg.connect() as conn:
        rows = (
            await conn.execute(sql, dict(tenant=stack.tenant_id, actor=stack.platform_user_id, run=run))
        ).all()
    assert len(rows) == len(uploads)
    assert {upload: checksum for _, upload, checksum in rows} == {
        str(item.upload_id): item.checksum for item in uploads
    }
    return {artifact: checksum for artifact, _, checksum in rows}


async def _history(client: httpx.AsyncClient, run: WebchatMessageAccepted) -> list[WebchatAttachment]:
    url = f"{WEB}/conversations/{run.conversation_id}/messages"
    first = _data(await client.get(url, params={"page_size": 1}), WebchatMessagePage)
    params = {"page_size": 1, "page": 2, "through_seq": first.through_seq}
    second = _data(await client.get(url, params=params), WebchatMessagePage)
    assert first.total == second.total == 2 and first.through_seq == second.through_seq
    (answer,), (question,) = first.items, second.items
    assert question.run_id == answer.run_id == run.run_id and question.seq < answer.seq
    assert question.role == "USER" and answer.role == "ASSISTANT" and answer.text
    return question.attachments


async def test_read_task_result_still_links_to_its_execution_from_history(
    gateway_stack: GatewayStack, chat: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stack = gateway_stack
    monkeypatch.setenv("E2E_ACC_DATABASE_URL", SharedSettings().require_database_url())
    result = await seed_task_result(argparse.Namespace(
        tenant=stack.tenant_id, user=str(stack.platform_user_id), agent=str(stack.agent_id),
        entry=str(stack.webchat_entry_id), title="核对报表",
    ))
    read = await chat.post(f"{WEB}/notifications/{result['notification_id']}/read")
    assert read.status_code == 200
    history = await chat.get(f"{WEB}/conversations/{result['conversation_id']}/messages")
    page = _data(history, WebchatMessagePage)
    assert [item.role for item in page.items] == ["USER", "ASSISTANT"]
    assert page.task_results == {uuid.UUID(result["run_id"]): [uuid.UUID(result["task_id"])]}
    detail = await chat.get(f"{WEB}/task-center/executions/{result['task_id']}")
    assert detail.status_code == 200
    assert detail.json()["data"]["execution_id"] == result["task_id"]


@pytest.mark.parametrize("draft", [True, False], ids=["upload-before-create", "existing-conversation"])
async def test_lost_replies_and_disconnected_stream_keep_one_upload_batch(
    gateway_stack: GatewayStack,
    chat: httpx.AsyncClient,
    pg: AsyncEngine,
    draft: bool,
) -> None:
    stack = gateway_stack
    if not draft:
        conversation = _data(await chat.send(_create(chat, stack)), WebchatConversationCreated, 201)
    async with _staged(chat, stack, pg) as uploads:
        cid = await _lost_creation(chat, stack, pg) if draft else conversation.conversation_id
        message = _question(cid, "请概括这两份材料的内容。", *uploads)
        await _lost(chat, _send(chat, stack, message), 202)
        original = await _receipt(pg, stack, message)
        files = await _files(pg, stack, original[1], uploads)
        run = await _submit(chat, stack, message)
        assert run.run_id == original[1]
        cursor = await _stream(chat, run.run_id, disconnect=True)
        replay = await _submit(chat, stack, message)
        assert replay.run_id == run.run_id
        await _stream(chat, run.run_id, after=cursor)
        await _assert_run(pg, stack, run)
        assert await _receipt(pg, stack, message) == original
        assert await _files(pg, stack, run.run_id, uploads) == files
        items = await _history(chat, run)
        assert len(items) == len(files) and all(item.available for item in items)
        assert {a.artifact_id: a.checksum for a in items} == files


@asynccontextmanager
async def _without_grant(stack: GatewayStack, pg: AsyncEngine) -> AsyncIterator[None]:
    """同一个有效会话只撤销本助手，按 Console 授权变更路径刷新 Redis。"""
    async with (
        AsyncSession(pg, expire_on_commit=False) as session,
        Redis.from_url(SharedSettings().require_redis_url(), decode_responses=True) as redis,
    ):
        principal = stack.tenant_id, stack.platform_user_id
        directory = ChatSessionDirectory(session, session_store=RedisSessionStore(redis))
        grant = await AgentAccessGrantRepository(session).find_active(*principal, stack.agent_id)
        assert grant is not None
        try:
            grant.is_deleted = True
            await session.flush()
            await directory.refresh_user(*principal)
            await session.commit()
            yield
        finally:
            grant.is_deleted = False
            await session.flush()
            await directory.refresh_user(*principal)
            await session.commit()


async def test_real_grant_revocation_and_invalid_login_are_distinct(
    gateway_stack: GatewayStack,
    chat: httpx.AsyncClient,
    pg: AsyncEngine,
) -> None:
    stack = gateway_stack
    created = _data(await chat.send(_create(chat, stack)), WebchatConversationCreated, 201)
    async with _staged(chat, stack, pg) as uploads:
        message = _question(created.conversation_id, "请核对两份材料。", *uploads)
        run = await _submit(chat, stack, message)
        await _stream(chat, run.run_id)
        file = (await _history(chat, run))[0]
        url = f"{WEB}/artifacts/{file.artifact_id}/content"
        params = {"conversation_id": str(run.conversation_id), "checksum": file.checksum}
        before = await chat.get(url, params=params)
        assert (
            before.status_code == 200
            and "sha256:" + hashlib.sha256(before.content).hexdigest() == file.checksum
        )
        async with _without_grant(stack, pg):
            entries = _data(await chat.get(f"{WEB}/entries"), WebchatEntryPage)
            assert stack.webchat_entry_id not in {item.entry_id for item in entries.items}
            _denied(await chat.get(url, params=params), 403, "FORBIDDEN")
            _denied(await chat.get(f"{WEB}/conversations/{run.conversation_id}/messages"), 403, "FORBIDDEN")
            _denied(await chat.send(_send(chat, stack, message)), 403, "FORBIDDEN")
        restored = await chat.get(url, params=params)
        assert restored.status_code == 200 and restored.content == before.content
        async with httpx.AsyncClient(
            base_url=stack.gateway_url,
            trust_env=False,
            cookies={"muad_chat_session": uuid.uuid4().hex},
            headers={"X-Chat-Context": chat.headers["X-Chat-Context"]},
        ) as invalid:
            _denied(await invalid.get(url, params=params), 401, "UNAUTHORIZED")
            _denied(await invalid.send(_send(invalid, stack, message)), 401, "UNAUTHORIZED")
        assert (await _submit(chat, stack, message)).run_id == run.run_id
        await _assert_run(pg, stack, run)
        await _receipt(pg, stack, message)


async def _wait_running(pg: AsyncEngine, stack: GatewayStack, run: uuid.UUID) -> None:
    sql = text("SELECT status FROM runtime.run_record WHERE tenant_id=:tenant AND id=:run AND NOT is_deleted")
    async with asyncio.timeout(30):
        while True:
            async with pg.connect() as conn:
                state = await conn.scalar(sql, dict(tenant=stack.tenant_id, run=run))
            if state == "RUNNING":
                return
            assert state == "CREATED", state
            await asyncio.sleep(0.05)


async def test_replaying_lost_stop_does_not_cancel_followup(
    gateway_stack: GatewayStack,
    chat: httpx.AsyncClient,
    pg: AsyncEngine,
) -> None:
    stack = gateway_stack
    created = _data(await chat.send(_create(chat, stack)), WebchatConversationCreated, 201)
    cid = created.conversation_id
    async with httpx.AsyncClient(base_url=stack.llm_url, trust_env=False) as probe:
        prior = (await probe.get("/script")).raise_for_status().json()["script"]
        try:
            (await probe.post("/script", json={"delay_ms": 3000})).raise_for_status()
            original = await _submit(chat, stack, _question(cid, "请详细说明如何准备一份年度总结。"))
            await _wait_running(pg, stack, original.run_id)
            url = f"{WEB}/runs/{original.run_id}/cancel"
            await _lost(chat, chat.build_request("POST", url), 200)
            await _stream(chat, original.run_id, expected="CANCELLED")
            await _assert_run(pg, stack, original, "CANCELLED")
            next_run = await _submit(chat, stack, _question(cid, "请只列出三个要点。"))
            assert next_run.run_id != original.run_id
            await _wait_running(pg, stack, next_run.run_id)
            replay = _data(await chat.post(url), WebchatRunCancelResult)
            assert replay.run_id == original.run_id and replay.status == "CANCELLED"
            await _stream(chat, next_run.run_id)
            await _assert_run(pg, stack, next_run)
            await _assert_run(pg, stack, original, "CANCELLED")
        finally:
            (await probe.post("/script", json=prior)).raise_for_status()


async def test_two_logins_keep_separate_conversations_and_observe_deletion(
    gateway_stack: GatewayStack,
    chat: httpx.AsyncClient,
) -> None:
    stack = gateway_stack
    async with _window(stack) as other:
        assert other.headers["X-Chat-Context"] != chat.headers["X-Chat-Context"]
        requests = [client.send(_create(client, stack)) for client in (chat, other)]
        first, second = [_data(r, WebchatConversationCreated, 201) for r in await asyncio.gather(*requests)]
        assert first.conversation_id != second.conversation_id
        url = f"{WEB}/conversations/{first.conversation_id}"
        assert (await other.get(url)).status_code == 200
        assert (await chat.delete(url)).status_code == 200
        _denied(await other.get(url), 404, "COMMON_NOT_FOUND")
        assert (await other.get(f"{WEB}/conversations/{second.conversation_id}")).status_code == 200
