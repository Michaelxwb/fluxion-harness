from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from muad_api import AppError
from muad_contracts import (
    DEFAULT_PAGE_SIZE,
    ArtifactDeliveryAuditRequest,
    BotSnapshotItem,
    BotSnapshotResponse,
    CancelSource,
    ChannelBindRequest,
    ChannelBindResponse,
    ChannelContext,
    ChannelEnvelope,
    ChannelResolveRequest,
    ChannelResolveResponse,
    ChannelSkillItem,
    ChannelSkillsResponse,
    InboundAuditRequest,
    RunRequest,
)
from muad_contracts.im import StopCommand
from muad_contracts.webchat import (
    ADMISSION_CONVERSATION_ID_HEADER,
    ADMISSION_EXECUTION_STATUS_HEADER,
    ADMISSION_RESUMED_HEADER,
    ADMISSION_RUN_ID_HEADER,
    ADMISSION_RUN_STATUS_HEADER,
    ChatPrincipalResponse,
    ExternalIdentityView,
    ExternalPrincipalResult,
)
from muad_im_connector.channels.wecom.sdk_port import WeComInboundEvent, WeComInboundMessage
from muad_im_gateway.application.runtime_client import SseEvent
from pydantic import SecretStr


class FakeConsoleClient:
    def __init__(self) -> None:
        self.resolve_response = ChannelResolveResponse(bound=False, entry_id=uuid4())
        self.resolve_error: AppError | None = None
        self.bind_response = ChannelBindResponse(platform_user_id=uuid4())
        self.bind_error: AppError | None = None
        self.skills: list[Any] = []
        self.bind_keys: list[str | None] = []
        self.skills_error: AppError | None = None
        self.bot_snapshot = BotSnapshotResponse(revision="rev-1")
        self.bots_error: AppError | None = None
        self.resolve_calls: list[ChannelResolveRequest] = []
        self.bind_calls: list[ChannelBindRequest] = []
        self.bots_calls = 0
        self.bots_channels: list[frozenset[str] | None] = []
        self.audit_calls: list[InboundAuditRequest] = []
        self.audit_error: AppError | None = None
        #: 交付审计（TASK-006/007）：E-06 靠它断言「交付结局有没有留痕、写了几次」
        self.delivery_audit_calls: list[tuple[ArtifactDeliveryAuditRequest, str]] = []
        self.delivery_audit_error: AppError | None = None
        #: CHAT 主体核验（API-12）与外部断言核验（API-16）：默认未配置即报错，
        #: 免得用例忘配却被当成"核验通过"。
        self.chat_principal_response: ChatPrincipalResponse | None = None
        self.chat_principal_error: AppError | None = None
        self.chat_principal_calls: list[tuple[SecretStr, str, UUID]] = []
        self.external_principal_response: ExternalPrincipalResult | None = None
        self.external_principal_error: AppError | None = None
        self.external_principal_calls: list[tuple[SecretStr, str, str, str]] = []
        #: API-01 权限查询：`GET /identity` 的 Console 侧调用记录。
        self.external_identity_response: ExternalIdentityView | None = None
        self.external_identity_error: AppError | None = None
        self.external_identity_calls: list[tuple[SecretStr, str, str, str, UUID | None]] = []

    async def resolve(
        self,
        request: ChannelResolveRequest,
        tenant_id: str,
    ) -> ChannelResolveResponse:
        self.resolve_calls.append(request)
        if self.resolve_error is not None:
            raise self.resolve_error
        return self.resolve_response

    async def bind(
        self,
        request: ChannelBindRequest,
        tenant_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> ChannelBindResponse:
        self.bind_calls.append(request)
        self.bind_keys.append(idempotency_key)
        if self.bind_error is not None:
            raise self.bind_error
        return self.bind_response

    async def bots(
        self,
        tenant_id: str,
        *,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        channels: frozenset[str] | None = None,
        include_secret: bool = True,
    ) -> BotSnapshotResponse:
        self.bots_calls += 1
        self.bots_channels.append(channels)
        if self.bots_error is not None:
            raise self.bots_error
        return self.bot_snapshot

    async def audit(self, request: InboundAuditRequest, tenant_id: str) -> None:
        self.audit_calls.append(request)
        if self.audit_error is not None:
            raise self.audit_error

    async def delivery_audit(self, request: ArtifactDeliveryAuditRequest, tenant_id: str) -> None:
        self.delivery_audit_calls.append((request, tenant_id))
        if self.delivery_audit_error is not None:
            raise self.delivery_audit_error

    async def channel_skills(
        self,
        agent_id: UUID,
        platform_user_id: UUID,
        tenant_id: str,
        *,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> ChannelSkillsResponse:
        if self.skills_error is not None:
            raise self.skills_error
        items = [ChannelSkillItem.model_validate(skill) for skill in self.skills]
        return ChannelSkillsResponse(items=items, page=page, page_size=page_size, total=len(items))

    async def chat_principal(
        self,
        session_token: SecretStr,
        *,
        tenant_id: str,
        chat_context: UUID,
    ) -> ChatPrincipalResponse:
        """API-12：默认未配置即抛错，避免用例忘了设响应却被当作核验通过。"""
        self.chat_principal_calls.append((session_token, tenant_id, chat_context))
        if self.chat_principal_error is not None:
            raise self.chat_principal_error
        if self.chat_principal_response is None:
            raise AssertionError("chat_principal_response not configured")
        return self.chat_principal_response

    async def external_principal(
        self,
        assertion: SecretStr,
        *,
        tenant_id: str,
        platform_key: str,
        channel: str,
    ) -> ExternalPrincipalResult:
        """API-16：记录「断言原文 / 部署租户 / 平台 / 通道」四个入参，其余同上。"""
        self.external_principal_calls.append((assertion, tenant_id, platform_key, channel))
        if self.external_principal_error is not None:
            raise self.external_principal_error
        if self.external_principal_response is None:
            raise AssertionError("external_principal_response not configured")
        return self.external_principal_response

    async def external_identity(
        self,
        assertion: SecretStr,
        *,
        tenant_id: str,
        platform_key: str,
        channel: str,
        entry_id: UUID | None = None,
    ) -> ExternalIdentityView:
        """API-01：记录五个入参（含「问哪个入口」），其余同上。"""
        self.external_identity_calls.append((assertion, tenant_id, platform_key, channel, entry_id))
        if self.external_identity_error is not None:
            raise self.external_identity_error
        if self.external_identity_response is None:
            raise AssertionError("external_identity_response not configured")
        return self.external_identity_response


def admission_headers(run_id: str | None = None) -> dict[str, str]:
    return {
        ADMISSION_RUN_ID_HEADER: run_id or str(uuid4()),
        ADMISSION_CONVERSATION_ID_HEADER: str(uuid4()),
        ADMISSION_RESUMED_HEADER: "0",
        ADMISSION_RUN_STATUS_HEADER: "RUNNING",
        ADMISSION_EXECUTION_STATUS_HEADER: '{"stage":"RUNNING"}',
    }


class FakeRuntimeClient:
    def _run_id(self) -> str:
        for event in self.events:
            if event.type == "run.created":
                return str(event.run_id or event.data.get("run_id") or "run-test")
        return "run-test"

    def __init__(self, events: list[SseEvent] | None = None) -> None:
        self.events = list(events or [])
        #: 断流重连（API-04）要回放的事件：默认空 ⇒ 重连立刻 EOF，由调用方决定尝试次数。
        self.reconnect_events: list[SseEvent] = []
        self.open_calls: list[tuple[str, int]] = []
        self.run_error: AppError | None = None
        self.reconnect_error: AppError | None = None
        self.conversation_error: AppError | None = None
        self.cancel_error: AppError | None = None
        self.run_requests: list[RunRequest] = []
        #: 每次提交带的幂等身份（缺省即 `request.message.id`）：重投沿用同一条消息的身份。
        self.run_keys: list[str | None] = []
        self.conversations: list[tuple[UUID, UUID]] = []
        self.conversation_keys: list[str | None] = []
        self.conversation_channels: list[ChannelContext] = []
        #: BFF 本地会话 id（client_ref），原样透传给 Owner 冻结。
        self.conversation_client_refs: list[str | None] = []
        self.cancel_calls: list[tuple[UUID, UUID]] = []
        self.cancel_sources: list[CancelSource] = []
        self.stop_commands: list[StopCommand] = []

    async def create_run(
        self,
        request: RunRequest,
        *,
        tenant_id: str,
        trace_id: str = "",
        idempotency_key: str | None = None,
        on_admitted: Callable[[str], Awaitable[None]] | None = None,
        replay_only: bool = False,
        on_sending: Callable[[], None] | None = None,
    ) -> AsyncIterator[SseEvent]:
        if on_sending is not None:
            on_sending()
        self.run_requests.append(request)
        self.run_keys.append(idempotency_key)
        if self.run_error is not None:
            raise self.run_error
        if on_admitted is not None:
            await on_admitted(self._run_id())
        for event in self.events:
            yield event

    async def open_events(
        self,
        run_id: str,
        *,
        tenant_id: str,
        after_seq: int = 0,
        trace_id: str = "",
    ) -> AsyncIterator[SseEvent]:
        self.open_calls.append((run_id, after_seq))
        if self.reconnect_error is not None:
            raise self.reconnect_error
        for event in self.reconnect_events:
            if event.seq is not None and event.seq <= after_seq:
                continue
            yield event

    async def create_conversation(
        self,
        agent_id: UUID,
        platform_user_id: UUID,
        *,
        tenant_id: str = "",
        trace_id: str = "",
        idempotency_key: str | None = None,
        channel: ChannelContext,
        client_ref: str | None = None,
    ) -> dict[str, Any]:
        if self.conversation_error is not None:
            raise self.conversation_error
        self.conversations.append((agent_id, platform_user_id))
        self.conversation_keys.append(idempotency_key)
        self.conversation_channels.append(channel)
        self.conversation_client_refs.append(client_ref)
        return {"conversation_id": str(uuid4())}

    async def cancel_active(
        self,
        agent_id: UUID,
        platform_user_id: UUID,
        *,
        command: StopCommand,
        tenant_id: str = "",
        trace_id: str = "",
        source: CancelSource,
    ) -> dict[str, Any]:
        self.cancel_calls.append((agent_id, platform_user_id))
        self.cancel_sources.append(source)
        self.stop_commands.append(command)
        if self.cancel_error is not None:
            raise self.cancel_error
        return {"run_id": str(uuid4()), "status": "CANCELLING"}


class FakeWeComSdkPort:
    def __init__(self, bot_id: str) -> None:
        self.bot_id = bot_id
        self.connected = False
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.fail_connect_times = 0
        self.auth_on_connect = True
        self.sent_texts: list[tuple[str, str]] = []
        self.replied_texts: list[tuple[str, str]] = []
        self.stream_updates: list[tuple[str, str, str, bool]] = []
        self.uploaded_media: list[tuple[bytes, str, str]] = []
        self.replied_media: list[tuple[str, str, str]] = []
        self.sent_media: list[tuple[str, str, str]] = []
        self._on_message: Callable[[WeComInboundMessage], None] | None = None
        self._on_event: Callable[[WeComInboundEvent], None] | None = None
        self._on_authenticated: Callable[[], None] | None = None
        self._on_disconnected: Callable[[str], None] | None = None
        self._on_error: Callable[[Exception], None] | None = None

    @property
    def is_connected(self) -> bool:
        return self.connected

    def on_message(self, callback: Callable[[WeComInboundMessage], None]) -> None:
        self._on_message = callback

    def on_event(self, callback: Callable[[WeComInboundEvent], None]) -> None:
        self._on_event = callback

    def on_authenticated(self, callback: Callable[[], None]) -> None:
        self._on_authenticated = callback

    def on_disconnected(self, callback: Callable[[str], None]) -> None:
        self._on_disconnected = callback

    def on_error(self, callback: Callable[[Exception], None]) -> None:
        self._on_error = callback

    async def connect(self) -> None:
        self.connect_calls += 1
        if self.connect_calls <= self.fail_connect_times:
            raise ConnectionError("fake connect failure")
        self.connected = True
        if self.auth_on_connect and self._on_authenticated is not None:
            self._on_authenticated()

    def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.connected = False

    async def send_text(self, chat_id: str, text: str) -> None:
        if not self.connected:
            raise RuntimeError("fake client not connected")
        self.sent_texts.append((chat_id, text))

    async def reply_text(self, reply_id: str, text: str) -> None:
        if not self.connected:
            raise RuntimeError("fake client not connected")
        self.replied_texts.append((reply_id, text))

    async def send_stream(self, reply_id: str, stream_id: str, content: str, *, finish: bool) -> None:
        if not self.connected:
            raise RuntimeError("fake client not connected")
        self.stream_updates.append((reply_id, stream_id, content, finish))

    async def upload_media(self, data: bytes, *, media_type: str, filename: str) -> str:
        if not self.connected:
            raise RuntimeError("fake client not connected")
        self.uploaded_media.append((data, media_type, filename))
        return f"media-{len(self.uploaded_media)}"

    async def reply_media(self, reply_id: str, *, media_type: str, media_id: str) -> None:
        if not self.connected:
            raise RuntimeError("fake client not connected")
        self.replied_media.append((reply_id, media_type, media_id))

    async def send_media(self, chat_id: str, *, media_type: str, media_id: str) -> None:
        if not self.connected:
            raise RuntimeError("fake client not connected")
        self.sent_media.append((chat_id, media_type, media_id))

    def push_message(self, message: WeComInboundMessage) -> None:
        if self._on_message is None:
            raise AssertionError("message callback not registered")
        self._on_message(message)

    def push_event(self, event: WeComInboundEvent) -> None:
        if self._on_event is None:
            raise AssertionError("event callback not registered")
        self._on_event(event)

    def emit_disconnected(self, reason: str = "code: 1006") -> None:
        self.connected = False
        if self._on_disconnected is not None:
            self._on_disconnected(reason)

    def emit_error(self, error: Exception) -> None:
        if self._on_error is not None:
            self._on_error(error)


class FakeWeComSdkFactory:
    def __init__(self, *, fail_connect_times: int = 0) -> None:
        self.fail_connect_times = fail_connect_times
        self.clients: list[FakeWeComSdkPort] = []
        self.secrets: list[tuple[str, str]] = []

    def __call__(self, bot_id: str, secret: str) -> FakeWeComSdkPort:
        client = FakeWeComSdkPort(bot_id)
        client.fail_connect_times = self.fail_connect_times
        self.clients.append(client)
        self.secrets.append((bot_id, secret))
        return client

    def latest(self) -> FakeWeComSdkPort:
        if not self.clients:
            raise AssertionError("no sdk client built yet")
        return self.clients[-1]


def make_envelope(
    text: str = "帮我检查设备",
    *,
    message_id: str = "msg-1",
    external_user_id: str = "ext-1",
    channel: str = "WECOM",
) -> ChannelEnvelope:
    return ChannelEnvelope(
        channel=channel,
        bot_id="bot-1",
        external_user_id=external_user_id,
        external_conversation_id="conv-1",
        message_id=message_id,
        received_at=datetime.now(UTC),
        text=text,
    )


def resolved_response(*, bound: bool = True, authorized: bool = True) -> ChannelResolveResponse:
    return ChannelResolveResponse(
        bound=bound,
        entry_id=uuid4(),
        agent_id=uuid4(),
        platform_user_id=uuid4() if bound else None,
        authorized=authorized,
    )


class ConsoleProcess:
    """真实 Console 服务进程（真实 socket + 真实 PG），与验收栈同一启动口径。

    供需要"真实 Console HTTP"的用例复用；调用方负责 start/stop。
    """

    READY_TIMEOUT_SEC = 15.0

    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._log = tempfile.NamedTemporaryFile(prefix="console-test-", suffix=".log")
        self.url = ""

    def start(self, tmp_root: Path) -> None:
        try:
            self._start(tmp_root)
        except BaseException as exc:
            try:
                self.stop()
            except Exception as cleanup:
                exc.add_note(f"Console cleanup failed: {cleanup!r}")
            raise

    def _start(self, tmp_root: Path) -> None:
        artifacts = tmp_root / "artifacts"
        cache = tmp_root / "skill-cache"
        artifacts.mkdir(parents=True, exist_ok=True)
        cache.mkdir(parents=True, exist_ok=True)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        self._process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "muad_console_platform.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "error",
            ],
            env={
                **os.environ,
                "ARTIFACT_ROOT": str(artifacts),
                "SKILL_CACHE_ROOT": str(cache),
            },
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )
        self.url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + self.READY_TIMEOUT_SEC
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                raise RuntimeError(f"console exited early ({self._process.returncode}) on port {port}")
            try:
                with httpx.Client(timeout=1.0) as client:
                    if client.get(f"{self.url}/healthz").status_code == 200:
                        return
            except httpx.HTTPError:
                time.sleep(0.1)
        raise RuntimeError(f"console did not become ready on port {port}")

    def stop(self) -> None:
        try:
            if self._process is not None and self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait(timeout=5)
        finally:
            self._log.close()


class StubConsole:
    """真实本地 HTTP 服务：uvicorn 线程 + 真实 socket，按用例脚本返回封套。"""

    READY_TIMEOUT_SEC = 10.0

    def __init__(self) -> None:
        self.handlers: dict[str, Callable[[Request], Awaitable[Response]]] = {}
        self.captured_headers: dict[str, dict[str, str]] = {}
        app = FastAPI()

        @app.api_route("/{path:path}", methods=["GET", "POST"])
        async def _dispatch(request: Request, path: str) -> Response:
            key = f"/{path}"
            self.captured_headers[key] = dict(request.headers)
            handler = self.handlers.get(key)
            if handler is None:
                return JSONResponse(
                    status_code=404, content={"code": "COMMON_NOT_FOUND", "msg": "no stub handler"}
                )
            return await handler(request)

        self._app = app
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.url = ""

    def json_response(self, path: str, payload: Any, status_code: int = 200) -> None:
        async def handler(_: Request) -> Response:
            return JSONResponse(status_code=status_code, content=payload)

        self.handlers[path] = handler

    def start(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        config = uvicorn.Config(self._app, host="127.0.0.1", port=port, log_level="error")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + self.READY_TIMEOUT_SEC
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        if not self._server.started:
            raise RuntimeError("stub console did not start")
        self.url = f"http://127.0.0.1:{port}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5)


def enabled_snapshot(items: list[BotSnapshotItem], revision: str) -> BotSnapshotResponse:
    """Match Console's enabled-only snapshot for the single-page WebChat fixtures."""
    enabled = [item for item in items if item.enabled]
    assert len(enabled) <= DEFAULT_PAGE_SIZE
    return BotSnapshotResponse(revision=revision, items=enabled, total=len(enabled))
