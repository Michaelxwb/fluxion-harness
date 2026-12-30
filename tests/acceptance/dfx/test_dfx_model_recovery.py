"""E-09 模型恢复验收：真实 Runtime、PostgreSQL、Redis 和 HTTP 模型探针。

只对目标 Run 注入故障。提炼等后台请求携带原文，因此先按请求用途排除，
再匹配业务请求的一次性标记，避免后台调用消费故障脚本或影响退避计时。

- 明确限流时按 Retry-After 等待，无响应头时指数退避，受 deadline 与取消约束。
- 5xx 和响应中断时结果未知，保留占用且不得自动重发。
- 每次尝试写独立审计，凭据只在请求头传输。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request, Response
from sqlalchemy import text

from tests.acceptance.dfx.environment import ENTRY_ID
from tests.acceptance.runtime.conftest import LiveStack
from tests.acceptance.runtime.conftest import (
    live_stack as _runtime_live_stack,  # noqa: F401  (跨 conftest 复用夹具，本模块同名夹具优先)
)
from tests.acceptance.task_schedule.environment import run_db
from tests.stop_command import stop_request

pytestmark = pytest.mark.integration

#: 固定外线线程：取消只带入口时必须能按「入口 + 线程」定位到同一会话。
RECOVERY_THREAD = "dfx-model-recovery"

@pytest.fixture(scope="module")
def live_stack(_runtime_live_stack: LiveStack) -> LiveStack:  # noqa: F811  (参数名即夹具名)
    """复用 runtime 验收栈（真实 Console/Runtime 服务 + 真实 PG/探针）。

    本模块只把种子模型的 `base_url` 指向自带的**故障探针**（真实 HTTP 端点），
    其余（Runtime/Console/PG/审计）全部复用既有真实栈。
    """
    return _runtime_live_stack


@pytest.fixture(autouse=True)
def _cancel_active_runs(live_stack: LiveStack) -> Iterator[None]:
    """每个 E-09 用例开始前收掉上一用例可能留下的活跃 Run。

    取消用例会在退避窗口内关闭 SSE，执行器可能晚于断言到达终态；下一个用例复用同一
    agent/user 时会被 `RUN_BUSY` 拒绝。这里只改测试库的运行态，不伪造业务结果。
    """

    async def cancel(factory: Any) -> None:
        async with factory() as session, session.begin():
            await session.execute(
                text(
                    "UPDATE runtime.run_record SET status = 'CANCELLED', end_time = now() "
                    "WHERE tenant_id = :tenant_id AND is_deleted = false AND status IN "
                    "('CREATED', 'RUNNING', 'WAITING_INPUT', 'WAITING_TOOL')"
                ),
                {"tenant_id": live_stack.tenant_id},
            )

    run_db(cancel)
    yield

MODEL_API_KEY = "recovery-probe-key-9f2c"
RUN_TIMEOUT_SEC = 60.0
CANCEL_TIMEOUT_SEC = 20.0
#: consolidation system 指令的固定开头（`memory_consolidation._instructions`），与
#: `tests/e2e/openai_probe_app.py` 的 `CONSOLIDATION_MARKER` 同口径：提炼输入保留来源用户
#: 文本（可能含目标 token），所以**先按用途排除提炼调用**，再在业务调用里匹配 token。
CONSOLIDATION_MARKER = "Consolidate this frozen conversation input"
#: 健康模型响应（目标 Run 走完脚本后的 `ok`，以及非目标调用一律用它）。
_OK_BODY = (
    '{"id":"cmpl-probe","object":"chat.completion","model":"gpt-4o-mini",'
    '"choices":[{"index":0,"finish_reason":"stop","message":'
    '{"role":"assistant","content":"probe-ok"}}],'
    '"usage":{"prompt_tokens":5,"completion_tokens":3}}'
)


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return ""


def _is_consolidation(body: dict[str, Any]) -> bool:
    """system 消息含提炼指令标记 ⇒ 该调用是后台提炼，不是目标 Run 的业务回合。"""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    return any(
        isinstance(message, dict)
        and message.get("role") == "system"
        and CONSOLIDATION_MARKER in _message_text(message)
        for message in messages
    )


# --------------------------------------------------------------------------- #
# 可注入故障的真实 HTTP 探针（Runtime 真调用它）
# --------------------------------------------------------------------------- #


def _truncated_response() -> Response:
    # 先发出 200 响应头再中断响应体。直接在路由抛异常会被转换成 HTTP 500。
    return Response(
        content=_OK_BODY[:-1],
        media_type="application/json",
        headers={"Content-Length": str(len(_OK_BODY.encode()))},
    )


class FaultProbe:
    """按脚本依次给出响应的真实 provider 端点；并记录每次调用的时刻。

    **只对本用例的目标 Run 投故障**：同一模型端点上还有记忆提炼等后台维护调用
    （consolidation 复用来源 Run 冻结的主模型，design §3.6.1），它们既会吃掉脚本里的
    500/429（把"两次重试"变成一次），也会混进 `gaps()` 污染退避观测。分类口径是
    **先按请求用途、再按 token**：system 指令含 `CONSOLIDATION_MARKER` 的提炼调用一律
    记为后台；业务调用里只有请求体含一次性 token（`_target_text`）的才计入 `calls`
    并消费 `plan`，其余按健康模型回 200、记在 `background_calls` 供排查。
    """

    def __init__(self) -> None:
        self.app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        self.plan: list[str] = []      # 'ok' | '429[:seconds]' | '500' | 'truncated' | 'hang'
        self.calls: list[float] = []   # 目标 Run 每次请求到达的 monotonic 时刻
        self.background_calls: list[float] = []  # 非目标调用（记忆提炼等后台维护）
        self.background_markers: list[str] = []  # 每次后台调用命中的当前 marker（便于隔离并发）
        self.marker: str = ""          # 目标 Run 的 token；空 = 业务调用不区分（按目标处理）
        self.auth_headers: list[str] = []
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

        @self.app.get("/healthz")
        async def healthz() -> dict[str, str]:  # pragma: no cover - 探针自检
            return {"status": "ok"}

        @self.app.post("/v1/chat/completions")
        async def completions(request: Request) -> Response:  # noqa: ANN202
            body = await request.json()
            off_target = self.marker and self.marker not in json.dumps(body, ensure_ascii=False)
            if _is_consolidation(body) or off_target:
                self.background_calls.append(time.monotonic())
                encoded = json.dumps(body, ensure_ascii=False)
                self.background_markers.append(
                    self.marker if self.marker and self.marker in encoded else ""
                )
                return Response(content=_OK_BODY, media_type="application/json")
            self.auth_headers.append(request.headers.get("authorization", ""))
            self.calls.append(time.monotonic())
            step = self.plan.pop(0) if self.plan else "ok"
            if step == "truncated":
                return _truncated_response()
            if step.startswith("429"):
                seconds = step.partition(":")[2]
                return Response(
                    content='{"error":{"message":"rate limited","type":"rate_limit_error"}}',
                    status_code=429,
                    headers={"Retry-After": seconds} if seconds else None,
                    media_type="application/json",
                )
            if step == "500":
                return Response(
                    content='{"error":{"message":"probe failure","type":"server_error"}}',
                    status_code=500,
                    media_type="application/json",
                )
            if step.startswith("hang"):
                await asyncio.sleep(float(step.split(":", 1)[1]))
            return Response(content=_OK_BODY, media_type="application/json")

    def start(self) -> str:
        config = uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="error")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            servers = getattr(self._server, "servers", None)
            if servers:
                port = servers[0].sockets[0].getsockname()[1]
                self.base_url = f"http://127.0.0.1:{port}"
                break
            time.sleep(0.02)
        assert self.base_url, "故障探针未能启动"
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)

    def gaps(self) -> list[float]:
        """相邻两次调用的时间间隔（秒）——退避/`Retry-After` 的观测口径。"""
        return [b - a for a, b in zip(self.calls, self.calls[1:], strict=False)]


@pytest.fixture(scope="module")
def fault_probe() -> Iterator[FaultProbe]:
    probe = FaultProbe()
    probe.start()
    try:
        yield probe
    finally:
        probe.stop()


# --------------------------------------------------------------------------- #
# 真实 PG：把种子模型指向本模块探针 + 可调 agent 策略；审计回读
# --------------------------------------------------------------------------- #


def _execute(statement: str, params: dict[str, Any]) -> None:
    """在**子线程**里跑独立事件循环访问真实 PG（`run_db`）：绝不在主线程用 `asyncio.run`,
    否则会把主线程的事件循环置空，导致本会话后续所有异步套件崩（"no current event loop"）。"""

    async def run(factory: Any) -> None:
        async with factory.begin() as connection:
            await connection.execute(text(statement), params)

    run_db(run)


def _select(statement: str, params: dict[str, Any]) -> list[Any]:
    async def run(factory: Any) -> list[Any]:
        async with factory() as connection:
            result = await connection.execute(text(statement), params)
            return list(result.all())

    return list(run_db(run))


def _point_model_at_probe(stack: LiveStack, probe: FaultProbe) -> None:
    # 执行入口在成员凭据行：把端点与密钥实值改到故障探针（逻辑模型已无旧执行列）
    _execute(
        "UPDATE control.model_credential SET base_url = :u, api_key = :k, update_time = now() "
        "WHERE id = ("
        " SELECT m.credential_id FROM control.model_deployment m "
        " WHERE m.model_id = :id AND m.is_deleted = false "
        " ORDER BY m.key, m.id LIMIT 1)",
        {"u": f"{probe.base_url}/v1", "k": MODEL_API_KEY, "id": stack.model_id},
    )


def _set_policy(stack: LiveStack, **policy: Any) -> None:
    _execute(
        "UPDATE control.agent_definition SET runtime_config_json = cast(:c as jsonb) WHERE id = :id",
        {"c": json.dumps(policy), "id": stack.agent_id},
    )


def _audit_rows(stack: LiveStack, run_id: str) -> list[dict[str, Any]]:
    rows = _select(
        "SELECT attempt, status, retry_reason, error_code, provider, model, "
        "       input_tokens, output_tokens, latency_ms "
        "FROM runtime.model_invocation_audit WHERE tenant_id = :t AND run_id = :r "
        "ORDER BY attempt",
        {"t": stack.tenant_id, "r": uuid.UUID(run_id)},
    )
    keys = ("attempt", "status", "retry_reason", "error_code", "provider", "model",
            "input_tokens", "output_tokens", "latency_ms")
    return [dict(zip(keys, row, strict=True)) for row in rows]


# --------------------------------------------------------------------------- #
# 驱动：真实 runtime 起 Run（SSE），返回终态事件
# --------------------------------------------------------------------------- #


def _payload(stack: LiveStack, text: str) -> dict[str, Any]:
    return {
        "agent_id": str(stack.agent_id),
        "platform_user_id": str(stack.platform_user_id),
        "channel": {
            "type": "WECOM",
            "entry_id": str(ENTRY_ID),
            "bot_id": "bot-acc",
            "external_conversation_id": RECOVERY_THREAD,
        },
        "message": {"id": f"m-{uuid.uuid4().hex[:8]}", "type": "text", "text": text},
    }


def _target_text(text: str) -> tuple[str, str]:
    """给入站文本加一次性 token，返回 (文本, token)。

    token 只用于让故障探针认出**本用例目标 Run**的模型调用（探针只看真实请求体）；
    同一租户里记忆提炼等后台维护调用不会带这个 token。
    """
    token = f"probe-{uuid.uuid4().hex[:10]}"
    return f"{text} [{token}]", token


def _run(
    stack: LiveStack,
    probe: FaultProbe,
    *,
    text: str = "hello",
    wait: float = RUN_TIMEOUT_SEC,
) -> list[dict[str, Any]]:
    """发起一轮真实 Run 并读完 SSE（终态事件在末尾）。"""
    target_text, token = _target_text(text)
    probe.marker = token
    events: list[dict[str, Any]] = []
    with httpx.Client(timeout=wait) as client:
        with client.stream(
            "POST", f"{stack.runtime_url}/v1/runs", json=_payload(stack, target_text),
            headers=stack.service_headers(),
        ) as response:
            assert response.status_code == 200, response.read()
            for line in response.iter_lines():
                if line.startswith("data:"):
                    events.append(json.loads(line[len("data:"):].strip()))
    return events


def _run_row(stack: LiveStack, run_id: str) -> dict[str, Any]:
    rows = _select(
        "SELECT status, error_code, error_message, cancel_requested FROM runtime.run_record "
        "WHERE tenant_id = :t AND id = :r",
        {"t": stack.tenant_id, "r": uuid.UUID(run_id)},
    )
    assert rows, "run 行不存在"
    return dict(zip(("status", "error_code", "error_message", "cancel_requested"), rows[0], strict=True))


# --------------------------------------------------------------------------- #
# E-09 用例
# --------------------------------------------------------------------------- #


def test_e09_rate_limit_retry_after_header_is_honoured(
    live_stack: LiveStack, fault_probe: FaultProbe
) -> None:
    """429 + `Retry-After`：按其等待后重试（响应头值优先于指数退避）。"""
    _point_model_at_probe(live_stack, fault_probe)
    _set_policy(live_stack, max_model_retries=3, deadline_ms=120_000)
    fault_probe.plan = ["429:1", "ok"]
    fault_probe.calls.clear()

    events = _run(live_stack, fault_probe)
    run_id = str(events[0]["run_id"])
    assert events[-1]["type"] == "run.completed", events[-1]
    assert run_id
    assert len(fault_probe.calls) == 2, f"应恰好重试一次：{len(fault_probe.calls)}"
    gap = fault_probe.gaps()[0]
    assert 0.9 <= gap <= 1.6, f"退避未按 Retry-After=1s：实测 {gap:.2f}s"

    rows = _audit_rows(live_stack, run_id)
    statuses = [row["status"] for row in rows]
    assert statuses[:2] == ["RETRY", "OK"], rows
    assert all(status == "OK" for status in statuses[1:]), rows
    assert rows[0]["retry_reason"] == "RATE_LIMITED", rows[0]


def test_e09_rate_limit_without_header_backs_off_exponentially(
    live_stack: LiveStack, fault_probe: FaultProbe
) -> None:
    """429 无 Retry-After 响应头时按指数退避重试。"""
    _point_model_at_probe(live_stack, fault_probe)
    # 4 次重试：退避 0.1/0.2/0.4/0.8s。只看前两段会被每次调用的分配/网络固定开销淹没
    # （CI 实测 0.196s vs 0.255s），用尾段（0.4/0.8）判定增长才稳定。
    _set_policy(live_stack, max_model_retries=4, deadline_ms=120_000)
    fault_probe.plan = ["429"] * 4 + ["ok"]
    fault_probe.calls.clear()

    events = _run(live_stack, fault_probe)
    run_id = str(events[0]["run_id"])
    assert events[-1]["type"] == "run.completed", events[-1]
    gaps = fault_probe.gaps()
    assert len(gaps) == 4, f"应恰好重试四次：{gaps}"
    # 指数：第 1 次≈base(0.1s)，第 3 次≈4*base(0.4s)，第 4 次≈8*base(0.8s)；留足调度余量
    assert 0.08 <= gaps[0] <= 0.45, gaps
    assert gaps[2] >= 0.3, f"第 3 段退避未达 0.4s 量级：{gaps}"
    assert gaps[3] >= 0.5, f"第 4 段退避未达 0.8s 量级：{gaps}"
    assert gaps[3] >= gaps[0] * 1.5, f"退避未呈指数增长：{gaps}"

    rows = _audit_rows(live_stack, run_id)
    assert [row["status"] for row in rows] == ["RETRY"] * 4 + ["OK"], rows
    assert {row["retry_reason"] for row in rows[:4]} == {"RATE_LIMITED"}, rows


@pytest.mark.parametrize("fault", ["500", "truncated"])
def test_e09_unknown_outcome_preserves_reservation_and_never_retries(
    live_stack: LiveStack, fault_probe: FaultProbe, fault: str
) -> None:
    """供方可能已经处理了请求，不能因为仍有重试预算就重发。"""
    _point_model_at_probe(live_stack, fault_probe)
    _set_policy(live_stack, max_model_retries=3, deadline_ms=120_000)
    fault_probe.plan = [fault, "ok"]
    fault_probe.calls.clear()

    events = _run(live_stack, fault_probe)
    run_id = str(events[0]["run_id"])
    assert events[-1]["type"] == "run.failed", events[-1]
    assert events[-1]["data"]["error_code"] == "MODEL_CALL_OUTCOME_UNKNOWN", events[-1]
    assert len(fault_probe.calls) == 1, fault_probe.calls
    assert fault_probe.plan == ["ok"]
    run = _run_row(live_stack, run_id)
    assert (run["status"], run["error_code"]) == ("FAILED", "MODEL_CALL_OUTCOME_UNKNOWN")
    rows = _audit_rows(live_stack, run_id)
    assert [(r["attempt"], r["status"], r["retry_reason"]) for r in rows] == [
        (0, "ERROR", "UNAVAILABLE"),
    ], rows
    evidence = _select(
        "SELECT state, settled_at FROM runtime.model_call_evidence "
        "WHERE tenant_id = :t AND owner_type = 'RUN' AND owner_id = :r",
        {"t": live_stack.tenant_id, "r": uuid.UUID(run_id)},
    )
    assert evidence == [("UNKNOWN", None)]


def test_e09_deadline_exhausted_fails_without_retrying(
    live_stack: LiveStack, fault_probe: FaultProbe
) -> None:
    """deadline 不足：不再重试，Run 失败终态（`_retry_delay` 判定后抛 `RunnerDeadlineExceeded`）。"""
    _point_model_at_probe(live_stack, fault_probe)
    # Retry-After(120s) 远大于剩余 deadline(约 30s) ⇒ 不重试。deadline 给足 30s，确保慢 runner
    # 上首次模型调用能在 deadline 耗尽前完成（否则退回 calls=0，只剩「deadline 太短」而非「不重试」）。
    _set_policy(live_stack, max_model_retries=3, deadline_ms=30_000)
    fault_probe.plan = ["429:120"] * 5
    fault_probe.calls.clear()

    events = _run(live_stack, fault_probe, wait=RUN_TIMEOUT_SEC)
    run_id = str(events[0]["run_id"])
    assert events[-1]["type"] == "run.failed", events[-1]
    assert len(fault_probe.calls) == 1, f"deadline 不足时不得重试：{len(fault_probe.calls)} 次"

    row = _run_row(live_stack, run_id)
    assert row["status"] == "FAILED", row
    # 生产口径：RunnerDeadlineExceeded 经 _error_code_for 落 RUN_DEADLINE_EXCEEDED
    # （async-tool-runtime TASK-004 起 deadline 有专属错误码；见 run_service._error_code_for）。
    assert row["error_code"] == "RUN_DEADLINE_EXCEEDED", row


def _cancel_during_backoff(
    live_stack: LiveStack, fault_probe: FaultProbe, cancel_text: str,
) -> tuple[float, list[dict[str, Any]]]:
    with httpx.Client(timeout=RUN_TIMEOUT_SEC) as client:
        streamed: list[dict[str, Any]] = []
        with client.stream(
            "POST", f"{live_stack.runtime_url}/v1/runs",
            json=_payload(live_stack, cancel_text),
            headers=live_stack.service_headers(),
        ) as response:
            assert response.status_code == 200, response.read()
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[len("data:"):].strip())
                streamed.append(event)
                if len(streamed) == 1:
                    assert event["type"] == "run.created", event
                    # `run.created` 只是受理事实：执行 Pod 可能还没领取。本用例验证的是
                    # 「退避等待中取消立即生效」，先等真实探针收到首个模型调用——此时 Run
                    # 必为 RUNNING，且已进入第一轮退避窗口。
                    deadline = time.monotonic() + RUN_TIMEOUT_SEC
                    while not fault_probe.calls and time.monotonic() < deadline:
                        time.sleep(0.05)
                    assert fault_probe.calls, "取消前探针未收到首个模型调用（Run 未进入执行）"
                    # 必须在流内发取消并**继续读完**：提前退出会关掉 SSE，执行器随之停摆
                    cancelled_at = time.monotonic()
                    cancelled = client.post(
                        f"{live_stack.runtime_url}/v1/runs/cancel-active",
                        **stop_request(live_stack.service_headers(), {
                            "agent_id": str(live_stack.agent_id),
                            "platform_user_id": str(live_stack.platform_user_id),
                            "source": {"entry_id": str(ENTRY_ID), "external_thread_id": RECOVERY_THREAD},
                        }),
                    )
                    assert cancelled.status_code == 200, cancelled.text
                    assert cancelled.json()["data"]["status"] == "CANCELLING", cancelled.text
    return cancelled_at, streamed


def test_e09_cancel_stops_retries_immediately(live_stack: LiveStack, fault_probe: FaultProbe) -> None:
    """等待中收到 cancel：退避 sleep 分片检查取消 ⇒ 立即停止，provider 调用数不再增长。"""
    _point_model_at_probe(live_stack, fault_probe)
    _set_policy(live_stack, max_model_retries=5, deadline_ms=120_000)
    fault_probe.plan = ["429:30"] * 10   # 首次调用后就进入长退避
    fault_probe.calls.clear()
    cancel_text, cancel_token = _target_text("cancel me")
    fault_probe.marker = cancel_token

    cancelled_at, streamed = _cancel_during_backoff(live_stack, fault_probe, cancel_text)
    cancel_to_terminal_sec = time.monotonic() - cancelled_at
    assert streamed[-1]["type"] == "run.completed", streamed[-1]
    assert streamed[-1]["data"]["status"] == "CANCELLED", streamed[-1]
    # **时间有界**：正确实现下退避 sleep 每 0.1s 检查取消，取消到终态应远小于当前 Retry-After(30s)；
    # 若取消感知失效（退避变成一次性 sleep），这里会等到 30s 才终止 ⇒ 该上界即判据。
    # 整跑负载下的调度/写盘抖动曾出现 5.1s（单跑 <1s）；放大到 10s 仍远小于 30s，判据不变。
    assert cancel_to_terminal_sec <= 10.0, f"取消未立即生效：{cancel_to_terminal_sec:.1f}s（Retry-After=30s）"

    row = _run_row(live_stack, str(streamed[0]["run_id"]))
    assert row["status"] == "CANCELLED", row
    calls_at_cancel = len(fault_probe.calls)
    time.sleep(1.0)   # 若仍在按 Retry-After=30 退避，这一秒内不会有新调用；有则说明未停止
    assert len(fault_probe.calls) == calls_at_cancel, "取消后重试未立即停止"


@pytest.mark.parametrize("final_step", ["ok", "500"])
def test_e09_audit_rows_carry_attempts_and_no_secret_plaintext(
    live_stack: LiveStack, fault_probe: FaultProbe, final_step: str
) -> None:
    """审计逐 attempt 一行且**不含密钥明文**（该表无 payload 列，api_key 只进 Authorization 头）。"""
    _point_model_at_probe(live_stack, fault_probe)
    _set_policy(live_stack, max_model_retries=3, deadline_ms=120_000)
    fault_probe.plan = ["429:1", "429", final_step]
    fault_probe.calls.clear()
    fault_probe.auth_headers.clear()

    events = _run(live_stack, fault_probe)
    success = final_step == "ok"
    assert events[-1]["type"] == ("run.completed" if success else "run.failed"), events[-1]
    assert len(fault_probe.calls) == 3
    run_id = str(events[0]["run_id"])
    rows = _audit_rows(live_stack, run_id)
    # 生产 writer（`AuditedModelProvider._invoke`）的 attempt 计数器**从 0 起算**
    assert [row["attempt"] for row in rows] == [0, 1, 2], rows
    assert [row["status"] for row in rows] == ["RETRY", "RETRY", "OK" if success else "ERROR"], rows
    assert [row["retry_reason"] for row in rows] == [
        "RATE_LIMITED", "RATE_LIMITED", None if success else "UNAVAILABLE",
    ], rows
    serialized = str(rows)
    assert MODEL_API_KEY not in serialized, "审计行不得出现密钥明文"
    assert "api_key" not in serialized
    # 探针侧确实收到了带 Bearer 的调用（证明密钥只走请求头，不进审计）
    assert fault_probe.auth_headers.count(f"Bearer {MODEL_API_KEY}") == 3


# --------------------------------------------------------------------------- #
# 探针分类：提炼调用按用途判为后台（评审条目 7）
# --------------------------------------------------------------------------- #


def _probe_completion(probe: FaultProbe, messages: list[dict[str, Any]]) -> httpx.Response:
    """直接向真实故障探针发一次 chat/completions（与 Runtime 的调用同形）。"""
    with httpx.Client(timeout=10) as client:
        return client.post(f"{probe.base_url}/v1/chat/completions", json={"messages": messages})


def test_e09_probe_truncates_body_after_success_headers(fault_probe: FaultProbe) -> None:
    fault_probe.marker = f"probe-{uuid.uuid4().hex[:10]}"
    fault_probe.plan = ["truncated"]
    with httpx.stream(
        "POST", f"{fault_probe.base_url}/v1/chat/completions",
        json={"messages": [{"role": "user", "content": fault_probe.marker}]},
    ) as response:
        assert response.status_code == 200
        with pytest.raises(httpx.RemoteProtocolError):
            response.read()
    assert fault_probe.plan == []


def test_e09_probe_classifies_consolidation_call_as_background(fault_probe: FaultProbe) -> None:
    """提炼输入保留来源用户文本（含目标 token）：不得消费业务脚本、不得计入 `calls`。

    评审条目 7 的定向复现：只看 token 的探针会把这条提炼调用当成目标 Run 的业务回合，
    弹出预设 500 并计入 `calls`（`target_calls=1/background_calls=0`）。
    """
    fault_probe.marker = f"probe-{uuid.uuid4().hex[:10]}"
    fault_probe.plan = ["500", "ok"]
    fault_probe.calls.clear()
    fault_probe.background_calls.clear()
    fault_probe.background_markers.clear()

    response = _probe_completion(
        fault_probe,
        [
            {"role": "system", "content": f"{CONSOLIDATION_MARKER} as unconfirmed AGENT memory."},
            {"role": "user", "content": f"记住：我偏好简洁回答 [{fault_probe.marker}]"},
        ],
    )

    assert response.status_code == 200, "提炼调用不得消费 500 故障脚本"
    assert fault_probe.plan == ["500", "ok"], "提炼调用不得弹出业务脚本"
    assert fault_probe.calls == [], "提炼调用不得计入目标 Run 的 calls"
    assert fault_probe.background_markers.count(fault_probe.marker) == 1, (
        fault_probe.background_calls,
        fault_probe.background_markers,
    )


def test_e09_probe_keeps_business_call_target_classification(fault_probe: FaultProbe) -> None:
    """业务回合仍按一次性 token 认目标并消费脚本：用途判定不得把业务调用算成后台。"""
    fault_probe.marker = f"probe-{uuid.uuid4().hex[:10]}"
    fault_probe.plan = ["500"]
    fault_probe.calls.clear()
    fault_probe.background_calls.clear()
    fault_probe.background_markers.clear()

    response = _probe_completion(
        fault_probe,
        [
            {"role": "system", "content": "You are an acceptance agent."},
            {"role": "user", "content": f"hello [{fault_probe.marker}]"},
        ],
    )

    assert response.status_code == 500
    assert fault_probe.plan == []
    # 只断言**本次请求**被认成目标：若它被算作后台，plan 不会被消费、calls 也不会增加。
    # 不断言 background_calls 为空——真实栈的提炼/其他维护调用可能在任意时刻晚到，
    # 它们本就该记在 background_calls（探针文档的口径），与本用例的业务分类无关。
    assert len(fault_probe.calls) == 1
