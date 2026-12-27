"""S-03 完整对话（MSSWWEB 全链路，真实 Console/Runtime/Worker/LLM 探针）。

这是整个需求最关键的一条：MSSW 的用户从「拿到权限」到「真的聊完一轮」，全程经
`soc-token` 认证、真实 Agent 执行、SSE 流式返回。它跑在真实栈上，所以能发现单测
发现不了的问题——比如网关认证通过但 Runtime 侧会话归属错、SSE 提前结束、历史读不回。

设计事实（决定了步骤顺序）：
- `/identity` 只回答权限，不建任何东西（幂等、可随时调用）；
- 建会话与发消息都要 `Idempotency-Key`（路由级必填头），重试时沿用相同请求、幂等键和 `message_id`；
- 事件流用 `event: run.terminal` 判定终态（与 WebChat 面同一套 EventBus 协议）。
"""

from __future__ import annotations

import re
import uuid

import httpx

from tests.acceptance.msswweb.conftest import MsswStack
from tests.e2e.mssw_token_factory import issue

IDENTITY = "/api/v1/msswweb/identity"
ENTRIES = "/api/v1/msswweb/entries"


def _token(mssw_stack: MsswStack) -> str:
    return issue(
        mssw_stack.platform,
        expert_id=mssw_stack.seed.expert_id,
        tenant_id=mssw_stack.seed.platform_tenant_id,
    )


def test_s03_full_conversation_over_mssw_surface(mssw_stack: MsswStack, gateway_client: httpx.Client) -> None:
    headers = mssw_stack.mssw_headers(_token(mssw_stack))
    # 事件流可能等真实模型输出，放宽读超时（httpx 默认 30s 对长流不够）
    gateway_client.timeout = httpx.Timeout(30.0, read=180.0)
    base = mssw_stack.gateway_url
    entry_id = mssw_stack.seed.entry_id

    _check_entry(gateway_client, base, headers, str(entry_id))

    # 3) 建会话
    created = gateway_client.post(
        f"{base}{ENTRIES}/{entry_id}/conversations",
        headers={**headers, "Idempotency-Key": f"s03-conv-{uuid.uuid4().hex[:8]}"},
        json={},
    )
    assert created.status_code == 201, created.text
    conversation_id = created.json()["data"]["conversation_id"]

    # 4) 发消息：202 + run_id
    submitted = gateway_client.post(
        f"{base}{ENTRIES}/{entry_id}/messages",
        headers={**headers, "Idempotency-Key": f"s03-msg-{uuid.uuid4().hex[:8]}"},
        json={
            "conversation_id": conversation_id,
            "message_id": f"m-{uuid.uuid4().hex[:8]}",
            "text": "你好，请用一句话介绍你自己。",
        },
    )
    assert submitted.status_code == 202, submitted.text
    run_id = submitted.json()["data"]["run_id"]
    assert run_id, submitted.text

    _check_stream(gateway_client, f"{base}/api/v1/msswweb/runs/{run_id}/events", headers)
    _check_conversation(gateway_client, f"{base}/api/v1/msswweb/conversations/{conversation_id}", headers)

    # 响应不得回显断言原文
    token = _token(mssw_stack)
    echo_headers = mssw_stack.mssw_headers(token)
    echo = gateway_client.get(f"{base}{IDENTITY}", headers=echo_headers)
    assert token not in echo.text, "断言原文不得出现在响应体里"


def _check_entry(gateway_client: httpx.Client, base: str, headers: dict[str, str], entry_id: str) -> None:
    # 1) 权限查询：允许，且 grants 指向本入口
    identity = gateway_client.get(f"{base}{IDENTITY}", headers=headers)
    assert identity.status_code == 200, identity.text
    identity_data = identity.json()["data"]
    assert identity_data["allowed"] is True
    assert entry_id in {grant["entry_id"] for grant in identity_data["grants"]}

    # 2) 入口列表：只列可用入口，且带 no-store（凭据不进缓存）
    entries = gateway_client.get(f"{base}{ENTRIES}", headers=headers)
    assert entries.status_code == 200, entries.text
    assert "no-store" in entries.headers.get("cache-control", "").lower()
    assert entry_id in {item["entry_id"] for item in entries.json()["data"]["items"]}


def _check_stream(client: httpx.Client, url: str, headers: dict[str, str]) -> None:
    with client.stream("GET", url, headers=headers) as stream:
        assert stream.status_code == 200, stream.read()
        assert stream.headers["content-type"].startswith("text/event-stream")
        body = stream.read().decode("utf-8")
    assert "event: run.terminal" in body, body[-800:]
    # 普通回复的正文由 delta 交付，message.completed 用于独立的助手消息。
    frames = re.findall(r"^id: (\d+)\nevent: ([\w.]+)$", body, re.MULTILINE)
    deltas = [seq for seq, event in frames if event == "message.delta"]
    assert deltas and frames[-1][1] == "run.terminal"
    cursor = deltas[-1]
    expected = [(seq, event) for seq, event in frames if int(seq) > int(cursor)]
    assert expected and expected[-1][1] == "run.terminal"
    for response in (
        client.get(url, headers={**headers, "Last-Event-ID": cursor}),
        client.get(url, headers=headers, params={"after_seq": cursor}),
    ):
        assert response.status_code == 200
        assert response.text.count("event: run.terminal") == 1
        assert re.findall(r"^id: (\d+)\nevent: ([\w.]+)$", response.text, re.MULTILINE) == expected


def _check_conversation(client: httpx.Client, url: str, headers: dict[str, str]) -> None:
    detail = client.get(url, headers=headers)
    assert detail.status_code == 200
    snapshot = detail.json()["data"]
    history = client.get(f"{url}/messages", headers=headers, params={"through_seq": snapshot["last_seq"]})
    assert history.status_code == 200, history.text
    roles = [item.get("role") for item in history.json()["data"]["items"]]
    assert "USER" in roles, history.text
    assert "ASSISTANT" in roles, history.text
    latest = client.get(f"{url}/messages", headers=headers)
    assert latest.status_code == 200
    assert latest.json()["data"]["items"] == history.json()["data"]["items"]

    watermark = {"notification_through_seq": snapshot["notification_through_seq"]}
    for _ in range(2):
        read = client.post(f"{url}/read", headers=headers, json=watermark)
        assert read.status_code == 200
        assert read.json()["data"] == {
            **watermark, "conversation_id": snapshot["conversation_id"], "has_unread": False,
        }
