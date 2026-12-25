from __future__ import annotations

from typing import Any, Protocol
from uuid import UUID

import httpx
from muad_contracts import (
    ResolveDefinitionRequest,
    ResolveDefinitionResponse,
    ScheduleAdmissionMaterials,
    ScheduleAdmissionRequest,
)

RESOLVE_DEFINITION_PATH = "/internal/runtime/resolve-definition"
SCHEDULE_MATERIALS_PATH = "/internal/runtime/schedule-admission-materials"
RESOLVE_UNAVAILABLE = "RESOLVE_UNAVAILABLE"


class ResolveTransportError(Exception):
    """resolve-definition 不可用或被业务拒绝。

    `code` 保留 Console 侧的稳定错误码（如 `AGENT_ACCESS_DENIED`），
    供 Schedule 记录失败原因；无法解析时为 `RESOLVE_UNAVAILABLE`。
    """

    def __init__(self, message: str, *, code: str = RESOLVE_UNAVAILABLE) -> None:
        super().__init__(message)
        self.code = code


def _failure_code(response: httpx.Response) -> str:
    try:
        code = response.json().get("code")
    except ValueError:
        return RESOLVE_UNAVAILABLE
    return code if isinstance(code, str) and code else RESOLVE_UNAVAILABLE


class ResolveDefinitionProtocol(Protocol):
    async def resolve(
        self, agent_id: UUID, actor_user_id: UUID, tenant_id: str
    ) -> ResolveDefinitionResponse: ...


class ScheduleMaterialsError(Exception):
    """受理材料被拒绝或不可用。

    `code` 是 Console 侧的稳定错误码；`data.admission_code` 给出**精确**原因
    （如 `SKILL_DISABLED`），`data.repair` 是用户修复动作键。transport 失败统一
    `RESOLVE_UNAVAILABLE`（临时）。
    """

    def __init__(
        self, message: str, *, code: str = RESOLVE_UNAVAILABLE, data: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.data = data or {}


class ScheduleMaterialsProtocol(Protocol):
    async def resolve_schedule_materials(
        self, tenant_id: str, payload: ScheduleAdmissionRequest
    ) -> ScheduleAdmissionMaterials: ...


def _failure_body(response: httpx.Response) -> tuple[str, dict[str, Any]]:
    try:
        body = response.json()
    except ValueError:
        return RESOLVE_UNAVAILABLE, {}
    if not isinstance(body, dict):
        return RESOLVE_UNAVAILABLE, {}
    code = body.get("code")
    data = body.get("data")
    return (
        code if isinstance(code, str) and code else RESOLVE_UNAVAILABLE,
        data if isinstance(data, dict) else {},
    )


class ConsoleResolveClient:
    def __init__(
        self, base_url: str, client: httpx.AsyncClient, *, service_token: str | None = None
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = client
        self._service_token = service_token

    async def resolve(
        self, agent_id: UUID, actor_user_id: UUID, tenant_id: str
    ) -> ResolveDefinitionResponse:
        # 定时触发**不经渠道**：交付通道属于 Schedule 的 `delivery_route`，不是 resolve 的输入
        # （resolve 只用 agent/actor）。为填一个没人读的字段在热路径上多打一次库不划算，
        # 更不能凭空编一个通道名（B-09）⇒ 显式省略。
        request = ResolveDefinitionRequest(
            agent_id=agent_id,
            actor_user_id=actor_user_id,
        )
        headers = {"X-Tenant-Id": tenant_id}
        if self._service_token:
            headers["X-Internal-Service"] = self._service_token
        try:
            response = await self._client.post(
                f"{self._base_url}{RESOLVE_DEFINITION_PATH}",
                json=request.model_dump(mode="json"),
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise ResolveTransportError(str(exc)) from exc
        if response.status_code >= 400:
            raise ResolveTransportError(
                f"resolve-definition returned status {response.status_code}",
                code=_failure_code(response),
            )
        body = response.json()
        return ResolveDefinitionResponse.model_validate(body["data"])

    async def resolve_schedule_materials(
        self, tenant_id: str, payload: ScheduleAdmissionRequest
    ) -> ScheduleAdmissionMaterials:
        headers = {"X-Tenant-Id": tenant_id}
        if self._service_token:
            headers["X-Internal-Service"] = self._service_token
        try:
            response = await self._client.post(
                f"{self._base_url}{SCHEDULE_MATERIALS_PATH}",
                json=payload.model_dump(mode="json"),
                headers=headers,
            )
        except httpx.HTTPError:
            raise ScheduleMaterialsError("schedule materials unavailable") from None
        if response.status_code >= 400:
            code, data = _failure_body(response)
            raise ScheduleMaterialsError(
                f"schedule-admission-materials returned status {response.status_code}",
                code=code,
                data=data,
            )
        try:
            body = response.json()
            return ScheduleAdmissionMaterials.model_validate(
                body.get("data") if isinstance(body, dict) else None
            )
        except ValueError:  # JSON 解码或 DTO 校验失败，禁止把响应内容带出客户端。
            raise ScheduleMaterialsError("invalid schedule materials response") from None
