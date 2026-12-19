"""Worker → Runtime 的站内入箱客户端（design §3.2/§3.5）。

外部消息由 `task.message_outbox` → Runtime 投递泵统一发送；Worker 只确认“站内结果已进
Runtime 持久收件箱”。只有明确 `data.persisted == true` 且 `task_id` 与本次提交一致才置
`SENT`；非法 JSON / 缺字段一律按未入箱处理（可重试），绝不把 HTTP 2xx 当送达。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from muad_api.security import INTERNAL_SERVICE_HEADER
from muad_contracts.webchat_events import WebchatTaskResultRegistration

#: Runtime 受信 Task 结果入箱端口（TASK-064 提供，TASK-068 接入）。
WEBCHAT_TASK_RESULTS_PATH = "/internal/webchat/task-results"
#: 统一封套的成功码（`api/harness-api`）：它不是失败原因。
SUCCESS_CODE = "0"


class DeliveryTransportError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class WebchatInboxReceipt:
    """Runtime 持久用户收件箱的入箱回执。

    `persisted=True` 只在 Runtime 已提交通知行之后返回；`duplicate=True` 表示重投命中
    原回执（不新占 seq、不新增未读）——两者都说明**结果已经进箱**。
    """

    status_code: int
    persisted: bool
    duplicate: bool
    error_code: str | None = None


class WebchatInboxClientProtocol(Protocol):
    """网页投递的受信入箱端口：把 Worker 真实持有的身份事实提交给 Runtime Owner。"""

    async def register_task_result(
        self, *, tenant_id: str, registration: WebchatTaskResultRegistration
    ) -> WebchatInboxReceipt: ...


class HttpWebchatInboxClient:
    """Runtime 受信入箱端口的 HTTP 客户端（TASK-068）。

    与内部服务同一门控（`X-Internal-Service` 服务身份 + `X-Tenant-Id` 租户）。网页用户
    离线时 socket 写入什么都留不下，只有 Runtime 提交后的收件箱行才是“结果送到了”。
    """

    def __init__(
        self, base_url: str, client: httpx.AsyncClient, *, service_token: str | None = None
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = client
        self._service_token = service_token

    async def register_task_result(
        self, *, tenant_id: str, registration: WebchatTaskResultRegistration
    ) -> WebchatInboxReceipt:
        headers = {"X-Tenant-Id": tenant_id}
        if self._service_token:
            headers[INTERNAL_SERVICE_HEADER] = self._service_token
        try:
            response = await self._client.post(
                f"{self._base_url}{WEBCHAT_TASK_RESULTS_PATH}",
                json=registration.model_dump(mode="json"),
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise DeliveryTransportError(str(exc)) from exc
        return _inbox_receipt(response, task_id=registration.task_id)


def _inbox_receipt(response: httpx.Response, *, task_id: uuid.UUID) -> WebchatInboxReceipt:
    """解析入箱回执；任何不完整/不匹配的形状一律按未入箱返回（调用方据此重试）。"""
    payload = _json_object(response)
    data = payload.get("data") if payload is not None else None
    if not isinstance(data, dict):
        return WebchatInboxReceipt(
            status_code=response.status_code,
            persisted=False,
            duplicate=False,
            error_code=_error_code(payload),
        )
    return WebchatInboxReceipt(
        status_code=response.status_code,
        persisted=data.get("persisted") is True and data.get("task_id") == str(task_id),
        duplicate=data.get("duplicate") is True,
        error_code=_error_code(payload),
    )


def _error_code(payload: dict[str, Any] | None) -> str | None:
    """封套里的**业务失败码**；成功码 `"0"` 不是失败原因，返回 None。"""
    code = payload.get("code") if payload is not None else None
    if not isinstance(code, str) or not code or code == SUCCESS_CODE:
        return None
    return code


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


__all__ = [
    "DeliveryTransportError",
    "HttpWebchatInboxClient",
    "WebchatInboxClientProtocol",
    "WebchatInboxReceipt",
]
