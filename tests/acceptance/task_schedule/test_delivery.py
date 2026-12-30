"""[S-03][E-05][B-143] Worker→真实 Gateway→Redis→本地渠道探针 最终投递。"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any, cast

import httpx
from muad_agent_runtime.application.task_client import WorkerTaskClient
from muad_contracts import DeliveryRouteInput, delivery_target_key
from sqlalchemy import text

from .environment import INTERNAL_TOKEN, LiveStack, run_async, run_db
from .helpers import submission_context

TERMINAL = {"COMPLETED", "FAILED", "CANCELLED"}


def _delivery_route(live_stack: LiveStack) -> DeliveryRouteInput:
    return DeliveryRouteInput(
        channel="WECOM",
        bot_id=live_stack.bot_id,
        external_user_id="e2e-external-user",
        external_conversation_id="e2e-conversation",
    )


def _submit_final_only(live_stack: LiveStack) -> str:
    context, resolved = submission_context(live_stack)
    context = replace(context, delivery_route=_delivery_route(live_stack))

    async def submit() -> dict[str, Any]:
        client = WorkerTaskClient(live_stack.worker_url, service_token=INTERNAL_TOKEN)
        try:
            return await client.submit_task(
                context,
                call_id="standalone-call",
                skill=resolved["skill"],
                input_data={"case": "final-delivery"},
            )
        finally:
            await client.aclose()

    return str(run_async(submit)["task_id"])


def _task_row(live_stack: LiveStack, task_id: str) -> dict[str, Any]:
    """投递事实以 `task.message_outbox` + `runtime.message_delivery` 为准。"""

    async def query(factory: Any) -> dict[str, Any]:
        async with factory() as session:
            status = (
                await session.execute(
                    text("SELECT status FROM task.task_execution WHERE tenant_id = :t AND id = :id"),
                    {"t": live_stack.tenant_id, "id": task_id},
                )
            ).scalar_one()
            outbox = (
                await session.execute(
                    text(
                        "SELECT status, message_key, attempts FROM task.message_outbox"
                        " WHERE tenant_id = :t AND task_id = :id AND kind = 'TASK_RESULT'"
                    ),
                    {"t": live_stack.tenant_id, "id": task_id},
                )
            ).one_or_none()
            delivery = (
                await session.execute(
                    text(
                        "SELECT status, target_key, delivered_at, attempt_count,"
                        " message_id, payload_json ->> 'text' AS delivery_text"
                        " FROM runtime.message_delivery"
                        " WHERE tenant_id = :t AND owner_type = 'TASK' AND owner_id = :id"
                    ),
                    {"t": live_stack.tenant_id, "id": task_id},
                )
            ).one_or_none()
            return {
                "status": status,
                "outbox_status": outbox[0] if outbox else None,
                "message_key": outbox[1] if outbox else None,
                "outbox_attempts": int(outbox[2]) if outbox else 0,
                "delivery_status": delivery[0] if delivery else None,
                "target_key": delivery[1] if delivery else None,
                "delivered_at": delivery[2] if delivery else None,
                "delivery_attempts": int(delivery[3]) if delivery else 0,
                "message_id": delivery.message_id if delivery else None,
                "delivery_text": delivery.delivery_text if delivery else None,
            }

    return cast(dict[str, Any], run_db(query))


def _wait(predicate: Any, timeout_sec: float = 90.0) -> Any:
    deadline = time.monotonic() + timeout_sec
    value = predicate()
    while not value and time.monotonic() < deadline:
        time.sleep(1.0)
        value = predicate()
    return value


def _my_deliveries(live_stack: LiveStack, http: httpx.Client) -> list[dict[str, Any]]:
    """只取**本栈 bot** 的投递 —— 探针是共享的，全局计数会数到别的套件。

    根因（2026-10-02 实测）：`claim` 不带租户谓词（`worker/claimer.py:20-27`，Worker 是无状态
    通用工作池，任务行自带 `tenant_id`），于是**别的域套件留下的可领取任务**会被本栈 Worker
    领走，并按本栈环境注入的探针 URL 投递 —— 探针里因此多出一条不属于本用例的投递，
    `assert len(deliveries) == 1` 这种**全局计数**断言随即偶发失败（实测：单独跑全绿，
    放进 `verify-e2e` 的 14 条 verifier 顺序里必红）。断言限定到本栈 bot 后，意图
    （"失败那次不计、成功恰好一条"）不变，但不再依赖别的套件的行为。
    """
    payload = http.get(f"{live_stack.channel_url}/probe/deliveries").json()
    return [item for item in payload["deliveries"] if item.get("bot_id") == live_stack.bot_id]


def test_s03_final_delivery_reaches_probe_once_and_is_deduped(
    live_stack: LiveStack, http: httpx.Client
) -> None:
    http.post(f"{live_stack.channel_url}/probe/reset")
    task_id = _submit_final_only(live_stack)

    def delivered() -> bool:
        return bool(_task_row(live_stack, task_id)["delivery_status"] == "DELIVERED")

    assert _wait(delivered), f"投递必须成功: {_task_row(live_stack, task_id)}"
    state = _task_row(live_stack, task_id)
    assert state["status"] == "COMPLETED"
    assert state["outbox_status"] == "APPLIED"
    assert state["delivery_status"] == "DELIVERED"
    assert state["message_key"] == f"execution:{task_id}:final"
    assert state["delivered_at"] is not None and state["delivery_attempts"] >= 1

    deliveries = _my_deliveries(live_stack, http)
    assert len(deliveries) == 1, deliveries

    # 按投递泵相同的接收者、Agent 和消息快照重放，真实 Gateway + Redis 不重复触达渠道。
    route = _delivery_route(live_stack)
    assert state["target_key"] == delivery_target_key(route)
    body = {
        "tenant_id": live_stack.tenant_id,
        "task_id": task_id,
        "delivery_key": state["message_key"],
        "target_key": state["target_key"],
        "agent_id": str(live_stack.agent_id),
        "platform_user_id": str(live_stack.platform_user_id),
        "message_id": state["message_id"],
        "route": route.model_dump(mode="json"),
        "message": {"type": "text", "text": state["delivery_text"]},
    }
    endpoint = f"{live_stack.gateway_url}/internal/deliveries"
    headers = live_stack.service_headers()
    replay = http.post(endpoint, headers=headers, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["duplicate"] is True
    conflict = http.post(endpoint, headers=headers, json={**body, "platform_user_id": None})
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_MISMATCH"
    assert _my_deliveries(live_stack, http) == deliveries


def test_e05_channel_rejection_is_not_reported_as_delivered(
    live_stack: LiveStack, http: httpx.Client
) -> None:
    """渠道明确拒绝时保留 FAILED，不伪造送达；业务执行结论仍是 COMPLETED。"""
    http.post(f"{live_stack.channel_url}/probe/reset")
    http.post(f"{live_stack.channel_url}/probe/fail-next", json={"count": 1})
    task_id = _submit_final_only(live_stack)

    def settled() -> bool:
        return bool(_task_row(live_stack, task_id)["delivery_status"] == "FAILED")

    assert _wait(settled), f"渠道失败必须落 FAILED: {_task_row(live_stack, task_id)}"
    state = _task_row(live_stack, task_id)
    assert state["outbox_status"] == "APPLIED", "交接受理成功，发送失败发生在 Runtime 泵"
    assert state["delivery_status"] == "FAILED"
    assert state["delivery_attempts"] >= 1
    probe_state = http.get(f"{live_stack.channel_url}/probe/state").json()
    assert probe_state["failures"] == 1, probe_state
    assert _my_deliveries(live_stack, http) == []
    assert state["status"] == "COMPLETED"
