"""E2E 用真实 OpenAI 兼容探测端点（真实 HTTP：健康响应 + 可选脚本化工具调用）。

行为由环境变量控制（请求时读取，便于同一进程内切换）：
- OPENAI_PROBE_DELAY_MS：响应前延迟毫秒数
- OPENAI_PROBE_FAIL=1：返回 500
- OPENAI_PROBE_REQUIRE_AUTH：非空时校验 Authorization: Bearer
- OPENAI_PROBE_TOOL_NAME：非空时首轮返回该工具调用，收到 tool 结果后返回最终文本
- 脚本还支持 **`tools`（工具序列）**：`POST /script {"tools":[{"name":…,"arguments":…}, …],
  "final_text":…}` —— 第 n 轮返回第 n 个工具调用，序列走完后才给 `final_text`。
  单工具脚本表达不了「先写、再交付」这类**多步**链路，而那是本需求的核心场景。
- OPENAI_PROBE_TOOL_ARGUMENTS：上述工具调用的 arguments（JSON 字符串，默认 `{"query": "ping"}`）
- OPENAI_PROBE_FINAL_TEXT：最终文本（默认 pong）
- 脚本 `tool_once` / env `OPENAI_PROBE_TOOL_ONCE=1`：工具调用**整段会话只给一次**。暂停后
  resume 时「最后一条 user 消息」是恢复输入（确认/选择），上一轮的工具结果落在它**之前**，
  默认口径会把同一轮的工具再调一次；置 1 时按整份 messages 判断"本轮已拿到工具结果"。
- 脚本 `consolidation_text` / env `OPENAI_PROBE_CONSOLIDATION_TEXT`：**仅**对 consolidation 调用
  （system 消息含 `Consolidate this frozen conversation input`）生效的文本。记忆提炼要求模型返回
  严格 JSON 批次（TASK-019/021），固定 `final_text` 表达不了；非空时该调用直接返回它。

**占位替换**（工具 arguments 与上述文本）：`$last_artifact_id`、`$source_conversation_id`
（consolidation system 指令里声明的当前会话）、`$root_conversation_id` / `$root_memory_key`
（consolidation 输入 `resume_ref` 里的原任务根；无 resume_ref 时回落当前会话与其 task key）。
占位只从**模型实际收到的请求**里取值，不引入任何进程外状态。

另提供 `GET /requests`：返回本进程收到的全部 chat/completions 请求体（最近 50 条），
供验收用例断言"模型实际收到了什么"（例如工具结果内容是否带 `saved: true`）。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()

DEFAULT_FINAL_TEXT = "pong"
#: 入站附件的文本引用形如 `notes.txt（text/plain，12 字节，附件 ID 4f0c…）`
ARTIFACT_ID_RE = re.compile(r"附件 ID ([0-9a-fA-F-]{36})")
ARTIFACT_ID_PLACEHOLDER = "$last_artifact_id"
DEFAULT_TOOL_ARGUMENTS = '{"query": "ping"}'
#: consolidation 调用的 system 指令固定开头（`memory_consolidation._instructions`）：
#: 用它区分「业务回合」与「提炼回合」，让 `consolidation_text` 只作用于后者。
CONSOLIDATION_MARKER = "Consolidate this frozen conversation input"
SOURCE_CONVERSATION_RE = re.compile(r"Current source conversation is ([0-9a-fA-F-]{36})")
RECORDED_LIMIT = 50
_received: list[dict[str, Any]] = []
#: 运行期脚本（`POST /script`）；空 = 用 env 默认
_script: dict[str, Any] = {}


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict)
        )
    return ""


def _is_external_tool_data(message: Any) -> bool:
    """TASK-004 起工具受理/结果回执渲染为**外部数据 USER 消息**（不再是 role=tool）。

    `[External tool data: …]` 是 `materialization.external_data` 的固定前缀；探针据此
    把「本轮已拿到工具事实」计入 completed，否则第二次模型调用会重复返回同一 tool_call。
    """
    return (
        isinstance(message, dict)
        and message.get("role") == "user"
        and isinstance(message.get("content"), str)
        and message["content"].startswith("[External tool data:")
    )


def _is_reattached_image(message: dict[str, object], previous: object) -> bool:
    """view_image 的工具结果后会附一条含图片的 user 消息，仍属于同一轮。"""
    content = message.get("content")
    return (
        isinstance(previous, dict)
        and previous.get("role") == "tool"
        and isinstance(content, list)
        and _message_text(message).startswith("[重看附件] ")
        and any(isinstance(part, dict) and part.get("type") == "image_url" for part in content)
    )


def _last_user_index(messages: list[Any]) -> int:
    """最后一条**业务** user 消息的下标（没有则 0，即整份都算"本轮"）。

    外部数据 USER 消息是工具回执而非新业务输入，不能当作本轮边界——否则它自己会被
    当成"最后一个 user"，其后的工具事实计数为空，探针会重复吐工具调用。
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if (
            isinstance(message, dict)
            and message.get("role") == "user"
            and not _is_external_tool_data(message)
            and not (index > 0 and _is_reattached_image(message, messages[index - 1]))
        ):
            return index
    return 0


def _last_artifact_id(messages: list[Any]) -> str:
    """从模型实际收到的上下文里取**最近一条**附件引用里的 ID（与真实模型看到的是同一份文本）。

    倒着找是必须的：历史轮次的附件也带 ID，正着找会拿到上一轮那个，工具于是读错文件。
    """
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        match = ARTIFACT_ID_RE.search(_message_text(message))
        if match:
            return match.group(1)
    return ""


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/requests")
async def received_requests() -> dict[str, list[dict[str, Any]]]:
    return {"requests": list(_received)}


@app.get("/script")
async def get_script() -> dict[str, Any]:
    return {"script": dict(_script)}


@app.post("/script")
async def set_script(request: Request) -> dict[str, Any]:
    """设定后续请求的模型行为；传 `{}` 即清除（回到 env 默认）。

    `delay_ms` 在这里就校验成非负整数：白名单只按 key 取值，不管值的形状，放到
    `/v1/chat/completions` 里再 `int()` 会变成一记 500，看起来像模型侧挂了。
    """
    payload = await request.json()
    if isinstance(payload, dict) and "delay_ms" in payload:
        delay_ms = payload["delay_ms"]
        if not isinstance(delay_ms, int) or isinstance(delay_ms, bool) or delay_ms < 0:
            return JSONResponse({"error": "delay_ms must be a non-negative integer"}, status_code=400)
    _script.clear()
    if isinstance(payload, dict):
        allowed = (
            "tool_name",
            "tool_arguments",
            "final_text",
            "tools",
            "delay_ms",
            "consolidation_text",
            "tool_once",
        )
        _script.update({key: payload[key] for key in allowed if key in payload})
    return {"script": dict(_script)}


def _substitute(arguments: str, messages: list[Any]) -> str:
    """`$last_artifact_id` 占位 → 从**模型实际看到的**上下文里倒着找最近一条附件 ID。"""
    if ARTIFACT_ID_PLACEHOLDER in arguments:
        arguments = arguments.replace(ARTIFACT_ID_PLACEHOLDER, _last_artifact_id(messages))
    return _substitute_conversation(arguments, messages)


def _substitute_conversation(text: str, messages: list[Any]) -> str:
    """会话/根引用占位：取值来源只有本次请求体（system 指令 + consolidation 输入）。"""
    placeholders = ("$source_conversation_id", "$root_conversation_id", "$root_memory_key")
    if not any(marker in text for marker in placeholders):
        return text
    source = _source_conversation_id(messages)
    root, key = _resume_root(messages) or (source, f"task.{source.replace('-', '')}" if source else "")
    for placeholder, value in (
        ("$source_conversation_id", source),
        ("$root_conversation_id", root),
        ("$root_memory_key", key),
    ):
        text = text.replace(placeholder, value)
    return text


def _source_conversation_id(messages: list[Any]) -> str:
    for message in messages:
        match = SOURCE_CONVERSATION_RE.search(_message_text(message))
        if match:
            return match.group(1)
    return ""


def _resume_root(messages: list[Any]) -> tuple[str, str] | None:
    """consolidation 输入里的 `resume_ref`（续接时固定原任务根；否则 None）。"""
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        try:
            payload = json.loads(_message_text(message))
        except ValueError:
            continue
        reference = payload.get("resume_ref") if isinstance(payload, dict) else None
        if isinstance(reference, dict) and isinstance(reference.get("root_conversation_id"), str):
            return reference["root_conversation_id"], str(reference.get("memory_key") or "")
    return None


def _has_tool_result(messages: list[Any]) -> bool:
    """整段会话里是否已有工具结果（`tool_once` 口径：resume 后不再重复要同一个工具）。"""
    return any(
        isinstance(message, dict)
        and (message.get("role") == "tool" or _is_external_tool_data(message))
        for message in messages
    )


def _is_consolidation(messages: list[Any]) -> bool:
    return any(
        isinstance(message, dict)
        and message.get("role") == "system"
        and CONSOLIDATION_MARKER in _message_text(message)
        for message in messages
    )


def _tool_call(name: str, arguments: str, *, index: int) -> dict[str, Any]:
    return {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"call-probe-{index}",
                            "type": "function",
                            "function": {"name": name, "arguments": arguments},
                        }
                    ],
                },
            }
        ]
    }


@app.get("/v1/models")
async def list_models() -> dict[str, list[dict[str, str]]]:
    return {"data": [{"id": "gpt-4o-mini", "object": "model"}]}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    delay_ms = int(_script.get("delay_ms", os.environ.get("OPENAI_PROBE_DELAY_MS", "0")))
    if delay_ms > 0:
        await asyncio.sleep(delay_ms / 1000)
    required = os.environ.get("OPENAI_PROBE_REQUIRE_AUTH", "")
    if required and request.headers.get("authorization") != f"Bearer {required}":
        return JSONResponse(
            {"error": {"message": "unauthorized", "type": "invalid_request_error"}},
            status_code=401,
        )
    if os.environ.get("OPENAI_PROBE_FAIL") == "1":
        return JSONResponse({"error": {"message": "probe failure"}}, status_code=500)

    body = await request.json()
    _received.append(body)
    del _received[:-RECORDED_LIMIT]
    messages = body.get("messages") or []
    consolidation_text = str(
        _script.get("consolidation_text") or os.environ.get("OPENAI_PROBE_CONSOLIDATION_TEXT", "")
    )
    if consolidation_text and _is_consolidation(messages):
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": _substitute_conversation(consolidation_text, messages),
                    },
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }
    tool_name = str(_script.get("tool_name") or os.environ.get("OPENAI_PROBE_TOOL_NAME", ""))
    tool_arguments = str(
        _script.get("tool_arguments") or os.environ.get("OPENAI_PROBE_TOOL_ARGUMENTS", DEFAULT_TOOL_ARGUMENTS)
    )
    # 「**本轮**已经拿到几个工具结果」——只看最后一条 user 消息之后的那些消息。
    # 不能看整份 messages：历史轮次里的 tool 消息会让探针以为本轮已经调过工具，于是
    # 直接给 final_text，脚本里的工具永远不被调用（实测：同一会话先跑过别的工具回合时必现）。
    completed = sum(
        1
        for message in messages[_last_user_index(messages) :]
        if isinstance(message, dict)
        and (message.get("role") == "tool" or _is_external_tool_data(message))
    )
    tool_once = _script.get("tool_once") or os.environ.get("OPENAI_PROBE_TOOL_ONCE", "")
    if tool_once is True or str(tool_once).lower() in ("1", "true"):
        # 暂停/resume 的恢复输入会让上面的窗口看不到上一轮的工具结果：整段会话已有结果即视为完成。
        completed = max(completed, 1) if _has_tool_result(messages) else completed
    steps = _script.get("tools")
    if isinstance(steps, list) and steps:
        # 工具序列：第 `completed` 步还没走完就再调一个，全部走完才落到 final_text。
        # 这一步**不看 `tool_name`**：序列形态本身就不设 `tool_name`（多步链路用它表达），
        # 挂在 `if tool_name` 下面会让它永远不生效——实测踩过，表现为"脚本设了但一个工具都没调"。
        if completed < len(steps):
            step = steps[completed] if isinstance(steps[completed], dict) else {}
            return _tool_call(
                str(step.get("name") or ""),
                _substitute(str(step.get("arguments") or "{}"), messages),
                index=completed + 1,
            )
    elif tool_name and completed == 0:
        return _tool_call(tool_name, _substitute(tool_arguments, messages), index=1)
    final_text = str(
        _script.get("final_text") or os.environ.get("OPENAI_PROBE_FINAL_TEXT", DEFAULT_FINAL_TEXT)
    )
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": final_text},
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
    }
