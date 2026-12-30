"""Real TLS WS → Connector → Redis → Gateway → Runtime/PG → reply; real HTTP media."""
from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Iterator

import httpx
import pytest
from muad_common import process_settings
from muad_common.redis_client import create_redis_client
from muad_contracts.im import inbound_batch_member_key
from muad_im_core.inbound_batch_journal import BatchRecord, RedisBatchJournal
from muad_im_gateway.application.attachment_gate import MAX_ATTACHMENT_BYTES

from tests.acceptance.im_gateway.environment import GatewayStack
from tests.acceptance.im_gateway.test_execution_progress import _wait_final
from tests.acceptance.im_gateway.test_wecom_attachments import (
    _callback,
    _fetch,
    _media_item,
    _mixed_body,
    _wait_audit_rows,
    _wait_connected,
    _wait_reply,
)
from tests.e2e.wecom_media_server import AES_KEY, MediaServer, wecom_ciphertext
from tests.e2e.wecom_probe_app import frame_text

pytestmark = pytest.mark.integration


@pytest.fixture
def media_source() -> Iterator[MediaServer]:
    media = MediaServer()
    try:
        yield media
    finally:
        media.close()


async def _push_text(stack: GatewayStack, message_id: str, text: str, *, chat_id: str | None = None) -> None:
    probe = await _wait_connected(stack)
    await probe.push_message(bot_id=stack.bot_id, message_id=message_id, text=text,
                             external_user_id=stack.bound_external_user_id,
                             chat_id=chat_id or stack.chat_id, reply_id=f"req-{message_id}")


async def _push_file(stack: GatewayStack, message_id: str, url: str) -> None:
    probe = await _wait_connected(stack)
    await probe.push_raw_frame(bot_id=stack.bot_id, frame=_callback(
        message_id, f"req-{message_id}", {"msgtype": "file", "file": {"url": url, "aeskey": AES_KEY}}))


async def _run_count(stack: GatewayStack, message_id: str) -> int:
    rows = await _fetch(
        "SELECT count(*) FROM runtime.run_record WHERE tenant_id=:t AND input_message_id=:m",
        {"t": stack.tenant_id, "m": message_id})
    return rows[0][0]


async def _pending_batch(stack: GatewayStack, message_id: str) -> BatchRecord:
    client = create_redis_client(process_settings().redis_url, decode_responses=True)
    try:
        async with asyncio.timeout(10):
            while True:
                batch_id = await client.get(
                    inbound_batch_member_key(stack.tenant_id, stack.bot_id, message_id))
                if batch_id:
                    record = await RedisBatchJournal(client).load(
                        tenant_id=stack.tenant_id, bot_id=stack.bot_id, batch_id=batch_id)
                    if record is not None and record.state == "PENDING":
                        return record
                await asyncio.sleep(0.05)
    finally:
        await client.aclose()


async def test_single_text_has_progress_and_one_final_reply(gateway_stack: GatewayStack) -> None:
    stack = gateway_stack
    probe = await _wait_connected(stack)
    marker = f"natural-{uuid.uuid4().hex}"
    since = len(probe.received)
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(f"{stack.llm_url}/script", json={
            "tool_name": "current_time", "tool_arguments": "{}", "final_text": marker, "delay_ms": 600})
        response.raise_for_status()
        try:
            await _push_text(stack, marker, "查询当前时间")
            frames = await _wait_final(probe, since, marker)
        finally:
            (await client.post(f"{stack.llm_url}/script", json={})).raise_for_status()
    assert any("思考中" in frame_text(frame) for frame in frames)
    assert any("执行中" in frame_text(frame) for frame in frames)
    assert sum(frame["body"]["stream"]["finish"] for frame in frames) == 1
    assert await _run_count(stack, marker) == 1


@pytest.mark.parametrize(("arrival", "download"), [(1.278, 3.823), (12.732, 6.0)])
async def test_s31_late_file_and_redelivery_are_read_in_one_run(
    gateway_stack: GatewayStack, media_source: MediaServer, arrival: float, download: float,
) -> None:
    """F-01 实测时序：文字到取件完成超过原单阶段上限，单独取件仍在期限内。"""
    stack = gateway_stack
    probe = await _wait_connected(stack)
    text_id, file_id = uuid.uuid4().hex, uuid.uuid4().hex
    prompt = "请读取本条消息附件的前 64 个字符，告诉我文件名、文件大小和第一行内容，不要读取全文"
    marker = f"S31-{uuid.uuid4().hex}"
    document = (marker + "\n").encode().ljust(16 * 1024 * 1024, b"x")
    url = media_source.serve(f"/{file_id}", wecom_ciphertext(document), filename="s31.txt", delay=download)
    script = {
        "tool_name": "read_attachment",
        "tool_arguments": '{"artifact_id": "$last_artifact_id", "limit": 64}',
        "final_text": marker,
    }
    since = len(probe.received)
    async with httpx.AsyncClient(timeout=10) as client:
        (await client.post(f"{stack.llm_url}/script", json=script)).raise_for_status()
        try:
            await _push_text(stack, text_id, prompt)
            first = await _pending_batch(stack, text_id)
            await asyncio.sleep(arrival)
            await _push_file(stack, file_id, url)
            joined = await _pending_batch(stack, file_id)
            assert joined.batch_id == first.batch_id and joined.members == (text_id, file_id)
            assert first.deadline_at is not None and joined.deadline_at is not None
            assert joined.deadline_at > first.deadline_at
            await _push_file(stack, file_id, url)
            await _push_text(stack, text_id, prompt)
            frames = await _wait_final(probe, since, marker)
        finally:
            (await client.post(f"{stack.llm_url}/script", json={})).raise_for_status()
    finished = [f for f in frames if f["body"]["stream"]["finish"]]
    assert [frame_text(f) for f in finished] == ["已收到 1 个附件", marker]
    assert all(f["headers"]["req_id"] == f"req-{text_id}" for f in finished)
    await _assert_single_attachment_read(stack, text_id, file_id, prompt, document, marker)


async def _assert_single_attachment_read(
    stack: GatewayStack, text_id: str, file_id: str, prompt: str, document: bytes, marker: str,
) -> None:
    rows = await _fetch(
        "SELECT r.input_message_id, r.input_text, a.storage_key, a.size, a.checksum, "
        "e.payload_json->>'tool_name', e.payload_json->>'status', e.payload_json->>'preview' "
        "FROM runtime.run_record r "
        "LEFT JOIN runtime.artifact a ON a.tenant_id=r.tenant_id AND a.run_id=r.id "
        "AND a.artifact_type='INBOUND_DOCUMENT' AND NOT a.is_deleted "
        "LEFT JOIN runtime.canonical_event e ON e.tenant_id=r.tenant_id AND e.run_id=r.id "
        "AND e.event_type='TOOL_CALL' "
        "WHERE r.tenant_id=:tenant AND r.input_message_id IN (:text_id, :file_id)",
        {"tenant": stack.tenant_id, "text_id": text_id, "file_id": file_id},
    )
    assert len(rows) == 1
    assert rows[0][:4] == (text_id, prompt, f"inbound/{file_id}/0", len(document))
    assert rows[0][4:7] == (hashlib.sha256(document).hexdigest(), "read_attachment", "OK")
    assert marker in rows[0][7]


@pytest.mark.parametrize(("count", "reason"), [
    (6, "ATTACHMENT_COUNT_EXCEEDED"), (1, "ATTACHMENT_TOO_LARGE"),
])
async def test_mixed_over_limit_rejects_text_and_files_together(
    gateway_stack: GatewayStack, media_source: MediaServer, count: int, reason: str,
) -> None:
    stack = gateway_stack
    probe = await _wait_connected(stack)
    token = uuid.uuid4().hex
    items = [{"msgtype": "text", "text": {"content": "请读取这些附件"}}]
    data = b"x" * (MAX_ATTACHMENT_BYTES + 1) if count == 1 else b"small"
    for i in range(count):
        url = media_source.serve(f"/{token}/{i}", wecom_ciphertext(data), filename=f"{i}.txt")
        items.append(_media_item("file", url))
    await probe.push_raw_frame(
        bot_id=stack.bot_id, frame=_callback(token, f"req-{token}", _mixed_body(items)),
    )
    assert await _wait_reply(probe, f"req-{token}")
    assert await _wait_audit_rows(stack.tenant_id, token) == [("FAILED", reason, count, 0, 0)]
    # 审计先于建 Run，留出原先会误执行文字的时间。
    await asyncio.sleep(2)
    assert await _run_count(stack, token) == 0


async def test_files_after_first_download_stay_in_one_run(
    gateway_stack: GatewayStack, media_source: MediaServer,
) -> None:
    stack = gateway_stack
    probe = await _wait_connected(stack)
    token = uuid.uuid4().hex
    ids = [f"{token}-{index}" for index in range(5)]
    prompt = "请逐个读取本条消息的附件，列出每个文件的文件名和第一行内容，不要读取全文。"
    since = len(probe.received)
    async with httpx.AsyncClient(timeout=10) as client:
        (await client.post(f"{stack.llm_url}/script", json={"final_text": token})).raise_for_status()
        try:
            await _push_text(stack, token, prompt)
            for index, mid in enumerate(ids):
                url = media_source.serve(f"/{mid}", wecom_ciphertext(mid.encode()), filename=f"{mid}.txt")
                await _push_file(stack, mid, url)
                if index == 0:
                    async with asyncio.timeout(8):
                        while not (stack.artifact_root / "inbound" / mid / "0").exists():
                            await asyncio.sleep(0.05)
                    await asyncio.sleep(1.102)
            await _wait_final(probe, since, token)
        finally:
            (await client.post(f"{stack.llm_url}/script", json={})).raise_for_status()
    rows = await _fetch(
        "SELECT r.input_message_id, a.checksum FROM runtime.run_record r "
        "LEFT JOIN runtime.artifact a ON a.tenant_id=r.tenant_id AND a.run_id=r.id "
        "AND a.artifact_type='INBOUND_DOCUMENT' AND NOT a.is_deleted "
        "WHERE r.tenant_id=:t AND r.input_message_id=ANY(:ids)",
        {"t": stack.tenant_id, "ids": [token, *ids]},
    )
    assert sorted(rows) == sorted((token, hashlib.sha256(mid.encode()).hexdigest()) for mid in ids)


async def test_failed_member_rejects_entire_batch(
    gateway_stack: GatewayStack, media_source: MediaServer,
) -> None:
    stack = gateway_stack
    token = uuid.uuid4().hex
    await _push_text(stack, token, "读取这次发送的全部附件")
    await _push_file(stack, f"{token}-file", f"{media_source.base_url}/expired")
    probe = await _wait_connected(stack)
    reply = await _wait_reply(probe, f"req-{token}")
    assert "本次未处理" in reply or "未处理" in reply
    assert await _run_count(stack, token) == 0
    assert await _run_count(stack, f"{token}-file") == 0


async def test_slow_media_does_not_block_other_route_text_or_command(
    gateway_stack: GatewayStack, media_source: MediaServer,
) -> None:
    stack = gateway_stack
    probe = await _wait_connected(stack)
    token = uuid.uuid4().hex
    url = media_source.serve(f"/{token}", wecom_ciphertext(b"slow input"), filename="slow.txt", delay=10)
    await _push_text(stack, token, "读取附件")
    await _push_file(stack, f"{token}-file", url)
    await _pending_batch(stack, f"{token}-file")
    await _push_text(stack, f"{token}-new", "/new", chat_id=f"other-{token}")
    reply = await _wait_reply(probe, f"req-{token}-new")
    assert reply
    assert not (stack.artifact_root / "inbound" / f"{token}-file").exists()
    async with httpx.AsyncClient(timeout=5) as client:
        response = await client.get(f"{stack.connector_url}/readyz")
        response.raise_for_status()
        assert response.json()["attachment_tasks"] > 0
    # A same-route command must close the unfinished batch honestly, without waiting for HTTP.
    await _push_text(stack, f"{token}-stop", "/stop")
    assert await _wait_reply(probe, f"req-{token}-stop")
    failure = await _wait_reply(probe, f"req-{token}")
    assert "未处理" in failure
    assert await _run_count(stack, token) == 0


async def test_restart_during_download_reports_original_batch_failure(
    gateway_stack: GatewayStack, media_source: MediaServer,
) -> None:
    stack = gateway_stack
    probe = await _wait_connected(stack)
    token = uuid.uuid4().hex
    await _push_text(stack, token, "读取全部附件")
    url = media_source.serve(f"/{token}", wecom_ciphertext(b"unfinished"), filename="slow.txt", delay=10)
    await _push_file(stack, f"{token}-file", url)
    await _pending_batch(stack, f"{token}-file")
    process = stack.processes["connector"]
    assert process._process is not None
    process._process.kill()
    process._process.wait(timeout=10)
    process.start()
    reply = await _wait_reply(probe, f"req-{token}")
    assert "未处理" in reply
    assert await _run_count(stack, token) == 0
    assert await _run_count(stack, f"{token}-file") == 0

    # 重新发送整批（新消息、同一路由）：旧失败批次不得卡住新批次。
    retry = f"{token}-retry"
    retry_file = f"{token}-retry-file"
    retry_url = media_source.serve(
        f"/{retry_file}", wecom_ciphertext(b"whole-batch-resend"), filename="resend.txt"
    )
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            f"{stack.llm_url}/script", json={"final_text": "RESEND-OK"}
        )
        response.raise_for_status()
        try:
            await _push_text(stack, retry, "重新发送全部附件")
            await _push_file(stack, retry_file, retry_url)
            async with asyncio.timeout(15):
                while await _run_count(stack, retry) == 0:
                    await asyncio.sleep(0.1)
            assert await _run_count(stack, retry) == 1
            async with asyncio.timeout(15):
                while not any(
                    frame_text(frame) == "RESEND-OK" and frame.get("body", {}).get("stream", {}).get("finish")
                    for frame in probe.replies
                    if (frame.get("headers") or {}).get("req_id") == f"req-{retry}"
                ):
                    await asyncio.sleep(0.2)
        finally:
            (await client.post(f"{stack.llm_url}/script", json={})).raise_for_status()
    assert await _run_count(stack, retry_file) == 0
    stored = stack.artifact_root / "inbound" / retry_file / "0"
    async with asyncio.timeout(5):
        while not stored.is_file():
            await asyncio.sleep(0.05)
    assert stored.read_bytes() == b"whole-batch-resend"


@pytest.mark.parametrize("media_first", [False, True])
async def test_overflow_tail_and_redelivery_never_start_a_run(
    gateway_stack: GatewayStack, media_source: MediaServer, media_first: bool,
) -> None:
    stack = gateway_stack
    probe = await _wait_connected(stack)
    token = uuid.uuid4().hex
    ids = [f"{token}-{index}" for index in range(7)]
    prompt = "请逐个读取本条消息中的附件，列出文件名"
    urls = [
        media_source.serve(f"/{mid}", wecom_ciphertext(mid.encode()), filename=f"{mid}.txt") for mid in ids
    ]
    if not media_first:
        await _push_text(stack, token, prompt)
    await _push_file(stack, ids[0], urls[0])
    if media_first:
        await _push_text(stack, token, prompt)
    async with asyncio.timeout(8):
        while not (stack.artifact_root / "inbound" / ids[0] / "0").is_file():
            await asyncio.sleep(0.05)
    await asyncio.sleep(1.102)
    for mid, url in zip(ids[1:], urls[1:], strict=True):
        await _push_file(stack, mid, url)
    await _push_file(stack, ids[-1], urls[-1])
    assert "分批" in await _wait_reply(probe, f"req-{token}")
    [audit] = await _wait_audit_rows(stack.tenant_id, token)
    assert audit[:3] == ("FAILED", "ATTACHMENT_COUNT_EXCEEDED", len(ids))
    await _push_file(stack, ids[-1], urls[-1])
    await _push_text(stack, f"{token}-new", "/new")
    assert await _wait_reply(probe, f"req-{token}-new")
    rows = await _fetch(
        "SELECT input_message_id FROM runtime.run_record WHERE tenant_id=:t AND input_message_id=ANY(:ids)",
        {"t": stack.tenant_id, "ids": [token, *ids]},
    )
    assert not rows
