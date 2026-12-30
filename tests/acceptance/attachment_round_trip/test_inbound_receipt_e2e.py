"""[TASK-004] S-04 / E-02：入站附件回执，与拒绝反馈**合并为至多一条**（RULE-04）。

不得 Mock 的真实边界：真实企微 WS 探针（官方 SDK 认证与收发）→ 真实网关进程 → 真实渠道帧
→ 真实 HTTP 媒体源（真实 AES-256-CBC 密文）→ 真实共享 artifact store。
断言落在**用户实际收到的帧文本**上（`frame_text` 统一取三种合法体的文本）。

多附件批次中只要有一件类型不受支持，就只发一条整批未处理的回执。
已落盘的文件照实计入审计，不能用它们创建部分执行的 Run。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from muad_api.catalog import MessageCatalog

from tests.acceptance.im_gateway.environment import (
    BOT_ID,
    BOUND_EXTERNAL_USER_ID,
    CHAT_ID,
    GatewayStack,
)
from tests.acceptance.im_gateway.test_connector_attachment_integrity import _run_count
from tests.acceptance.im_gateway.test_wecom_attachments import _stored, _wait_audit_rows, _wait_reply
from tests.e2e.wecom_media_server import AES_KEY, MediaServer, png_fixture, wecom_ciphertext
from tests.e2e.wecom_probe_app import WeComProbe, frame_text

pytestmark = pytest.mark.e2e

CATALOG_PATH = Path(__file__).resolve().parents[3] / "config" / "api-messages.yaml"
CATALOG = MessageCatalog(CATALOG_PATH)
LOCALE = "zh-CN"

WAIT_SEC = 150.0
#: 收到回执后再静默这么久，用来确认**没有第二条**附件相关反馈跟上来
SETTLE_SEC = 3.0

PNG = png_fixture("purple")
TXT = b"notes for the receipt case"
#: 不在白名单 → 实检拒绝（原因码 ATTACHMENT_TYPE_NOT_ALLOWED）
EXE = b"MZ" + b"not-whitelisted" * 4

TYPE_NOT_ALLOWED = "ATTACHMENT_TYPE_NOT_ALLOWED"


# --------------------------------------------------------------------- 驱动与观测


def _callback(message_id: str, reply_id: str, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "cmd": "aibot_msg_callback",
        "headers": {"req_id": reply_id},
        "body": {
            "msgid": message_id,
            "chatid": CHAT_ID,
            "from": {"userid": BOUND_EXTERNAL_USER_ID},
            **body,
        },
    }


def _msgtype_for(media_type: str) -> str:
    """MIME → **协议 msgtype**。

    企微回调里的 `msgtype` 只有 `image` / `file` 两个取值，**MIME 不是 msgtype**——
    真正的 MIME 由文件的 `Content-Disposition` 文件名推出来（网关按扩展名判类型、
    再按白名单门控）。把 MIME 当 `msgtype` 写进去，适配器会**整项丢弃**（不认识的形态不产出
    媒体引用），表现为"推了 3 个附件、一个都没落盘、也没有任何回执"——而服务端不会报错。

    本条在 2026-10-03 被 TASK-010 的端到端基线照出来：本文件此前是 `e2e_deferred`
    （只写不跑），所以这个帧形状**从没被执行过**；兄弟套件
    `tests/acceptance/im_gateway/test_wecom_attachments.py` 一直用的是 `image` / `file`，故一直是绿的。
    """
    return "image" if media_type.startswith("image/") else "file"


def _item(media_type: str, url: str) -> dict[str, Any]:
    msgtype = _msgtype_for(media_type)
    return {"msgtype": msgtype, msgtype: {"url": url, "aeskey": AES_KEY}}


def _mixed(*items: dict[str, Any]) -> dict[str, Any]:
    return {"msgtype": "mixed", "mixed": {"msg_item": list(items)}}


def _new_message() -> tuple[str, str]:
    token = uuid.uuid4().hex[:8]
    return f"s04-{token}", f"req-s04-{token}"


async def _wait_connected(stack: GatewayStack) -> Any:
    probe = stack.ws_probe
    deadline = time.monotonic() + WAIT_SEC
    while time.monotonic() < deadline:
        if probe.frames_of("aibot_subscribe"):
            return probe
        await asyncio.sleep(0.2)
    raise AssertionError("WS 探针未在时限内完成订阅")


def _texts_for(probe: WeComProbe, reply_id: str) -> list[str]:
    return [
        frame_text(frame)
        for frame in probe.replies
        if (frame.get("headers") or {}).get("req_id") == reply_id
    ]


async def _assert_batch_rejected(
    stack: GatewayStack, message_id: str, reply_id: str, count: int, stored: tuple[bytes, ...]
) -> None:
    probe = stack.ws_probe
    assert probe is not None
    await _wait_reply(probe, reply_id)
    await asyncio.sleep(SETTLE_SEC)
    reason = CATALOG.message(TYPE_NOT_ALLOWED, LOCALE, {"type": "application/octet-stream"})
    expected = CATALOG.message("ATTACHMENT_BATCH_INCOMPLETE", LOCALE, {"reason": reason})
    assert _texts_for(probe, reply_id) == [expected]
    assert await _wait_audit_rows(stack.tenant_id, message_id) == [
        ("FAILED", TYPE_NOT_ALLOWED, count, len(stored), sum(map(len, stored)))
    ]
    assert sorted(_stored(stack.artifact_root, message_id).values()) == sorted(stored)
    assert await _run_count(stack, message_id) == 0


# --------------------------------------------------------------------------- 场景


async def test_s04_partial_acceptance_sends_exactly_one_merged_receipt(
    gateway_stack: GatewayStack, media_server: MediaServer
) -> None:
    """S-04：两件落盘、一件类型被拒时，整批不执行且只发一条拒绝回执。"""
    probe = await _wait_connected(gateway_stack)
    message_id, reply_id = _new_message()
    routes = [
        ("image/png", PNG, "shot.png"),
        ("text/plain", TXT, "notes.txt"),
        ("application/x-msdownload", EXE, "payload.exe"),
    ]
    items = [
        _item(mime, media_server.serve(f"/s04/{message_id}/{index}", wecom_ciphertext(data),
                                       filename=name))
        for index, (mime, data, name) in enumerate(routes)
    ]

    await probe.push_raw_frame(
        bot_id=BOT_ID, frame=_callback(message_id, reply_id, _mixed(*items))
    )

    await _assert_batch_rejected(gateway_stack, message_id, reply_id, len(items), (PNG, TXT))


async def test_e02_all_rejected_sends_only_the_rejection_not_a_receipt(
    gateway_stack: GatewayStack, media_server: MediaServer
) -> None:
    """E-02：全部被拒 → **只发一条拒绝说明**，不叠加回执（叠加就成了第二条）。"""
    probe = await _wait_connected(gateway_stack)
    message_id, reply_id = _new_message()
    items = [
        _item(
            "application/x-msdownload",
            media_server.serve(f"/e02/{message_id}/{index}", wecom_ciphertext(EXE),
                               filename=f"payload-{index}.exe"),
        )
        for index in range(2)
    ]

    await probe.push_raw_frame(
        bot_id=BOT_ID, frame=_callback(message_id, reply_id, _mixed(*items))
    )

    await _assert_batch_rejected(gateway_stack, message_id, reply_id, len(items), ())
