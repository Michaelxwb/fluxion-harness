"""API-30 Console 管理员入口：先授权审计 COMMIT，再调 Runtime，最后结果审计补写。

顺序固定为：管理员鉴权/租户/参数校验（API 层）→ 写 `control.config_audit_log`
授权审计并 COMMIT（确定性 PK，绑定 tenant/actor/attempt/操作/证据摘要/override）→
经服务身份调用 Runtime API-30（PG 证据终态 COMMIT 后 Redis SETTLE）→ 写结果审计
（确定性 PK，可幂等补写）。授权审计失败不释放；同 action_id 内容不一致直接拒绝。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

import httpx
from muad_api import AppError, write_config_audit
from muad_api.context import current_trace_id
from muad_api.error_codes import ErrorCode
from muad_api.security import INTERNAL_SERVICE_HEADER
from muad_contracts.model_control import (
    ADMIN_SETTLE_AUTHORIZE_ACTION,
    ADMIN_SETTLE_RESOURCE_TYPE,
    ADMIN_SETTLE_RESULT_ACTION,
    ModelControlAdminSettlement,
    ModelControlAdminSettlementRequest,
    ModelControlAdminSettlementResult,
    admin_settle_authorization_audit_id,
    admin_settle_authorization_payload,
    admin_settle_evidence_digest,
    admin_settle_result_audit_id,
    admin_settle_result_payload,
)
from muad_logging import get_logger
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.control import ConfigAuditLog
from .audit_service import AuditActor

logger = get_logger(__name__)

TENANT_HEADER = "X-Tenant-Id"
TRACE_HEADER = "X-Trace-Id"
ADMIN_SETTLE_PATH = "/internal/model-capacity/admin/unknown/{call_attempt_id}/settle"
DEFAULT_TIMEOUT_SEC = 5.0


def _error_code(payload: Any) -> str:
    if isinstance(payload, dict):
        code = payload.get("code")
        if isinstance(code, str) and code:
            return code
    return str(ErrorCode.COMMON_INTERNAL_ERROR)


def _decode(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


class RuntimeModelControlAdminClient:
    """Console → Runtime API-30 的受信客户端；不重试、不写本地状态。"""

    def __init__(
        self,
        base_url: str,
        *,
        service_token: str | None = None,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        headers = {INTERNAL_SERVICE_HEADER: service_token} if service_token else {}
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout_sec,
            transport=transport,
            headers=headers,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def settle_unknown(
        self,
        *,
        tenant_id: str,
        call_attempt_id: uuid.UUID,
        request: ModelControlAdminSettlementRequest,
        trace_id: str = "",
    ) -> ModelControlAdminSettlementResult:
        headers = {TENANT_HEADER: tenant_id}
        if trace_id:
            headers[TRACE_HEADER] = trace_id
        path = ADMIN_SETTLE_PATH.format(call_attempt_id=call_attempt_id)
        try:
            response = await self._client.post(
                path, json=request.model_dump(mode="json"), headers=headers
            )
        except httpx.HTTPError:
            logger.warning("model_control_admin_request_failed path=%s", path)
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from None
        payload = _decode(response)
        if response.status_code >= 400:
            raise AppError(_error_code(payload))
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            logger.warning("model_control_admin_envelope_invalid path=%s", path)
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        try:
            return ModelControlAdminSettlementResult.model_validate(data)
        except ValidationError:
            logger.warning("model_control_admin_response_invalid path=%s", path)
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR) from None


class ModelControlAdminService:
    def __init__(
        self,
        session: AsyncSession,
        runtime: RuntimeModelControlAdminClient,
    ) -> None:
        self._session = session
        self._runtime = runtime

    async def settle_unknown(
        self,
        *,
        tenant_id: str,
        actor: AuditActor,
        call_attempt_id: uuid.UUID,
        body: ModelControlAdminSettlement,
    ) -> ModelControlAdminSettlementResult:
        digest = admin_settle_evidence_digest(
            call_attempt_id=call_attempt_id,
            outcome=body.outcome,
            usage=body.usage,
            remote_completion=body.remote_completion,
            admin_override=body.admin_override,
            override_reason=body.override_reason,
        )
        await self._ensure_authorization(
            tenant_id=tenant_id,
            actor=actor,
            call_attempt_id=call_attempt_id,
            body=body,
            evidence_digest=digest,
        )
        request = ModelControlAdminSettlementRequest(
            action_id=body.action_id,
            actor_user_id=actor.account_id,
            operation=body.operation,
            outcome=body.outcome,
            usage=body.usage,
            remote_completion=body.remote_completion,
            admin_override=body.admin_override,
            override_reason=body.override_reason,
            evidence_digest=digest,
        )
        result = await self._runtime.settle_unknown(
            tenant_id=tenant_id,
            call_attempt_id=call_attempt_id,
            request=request,
            trace_id=current_trace_id() or "",
        )
        await self._ensure_result_audit(
            tenant_id=tenant_id,
            actor=actor,
            call_attempt_id=call_attempt_id,
            body=body,
            evidence_digest=digest,
            result=result,
        )
        return result

    async def _ensure_authorization(
        self,
        *,
        tenant_id: str,
        actor: AuditActor,
        call_attempt_id: uuid.UUID,
        body: ModelControlAdminSettlement,
        evidence_digest: str,
    ) -> None:
        audit_id = admin_settle_authorization_audit_id(tenant_id, body.action_id)
        payload = admin_settle_authorization_payload(
            action_id=body.action_id,
            call_attempt_id=call_attempt_id,
            actor_user_id=actor.account_id,
            evidence_digest=evidence_digest,
            outcome=body.outcome,
            usage=body.usage,
            remote_completion=body.remote_completion,
            admin_override=body.admin_override,
            override_reason=body.override_reason,
        )
        await write_config_audit(
            self._session,
            actor_user_id=actor.account_id,
            resource_type=ADMIN_SETTLE_RESOURCE_TYPE,
            resource_id=call_attempt_id,
            action=ADMIN_SETTLE_AUTHORIZE_ACTION,
            before=None,
            after=payload,
            tenant_id=tenant_id,
            source_ip=actor.source_ip,
            audit_id=audit_id,
            ignore_conflict=True,
        )
        await self._session.commit()
        row = await self._session.get(ConfigAuditLog, audit_id)
        self._require_audit_row(
            row,
            tenant_id=tenant_id,
            actor_id=actor.account_id,
            call_attempt_id=call_attempt_id,
            action=ADMIN_SETTLE_AUTHORIZE_ACTION,
            payload=payload,
        )
        await self._session.commit()

    async def _ensure_result_audit(
        self,
        *,
        tenant_id: str,
        actor: AuditActor,
        call_attempt_id: uuid.UUID,
        body: ModelControlAdminSettlement,
        evidence_digest: str,
        result: ModelControlAdminSettlementResult,
    ) -> None:
        audit_id = admin_settle_result_audit_id(tenant_id, body.action_id)
        payload = admin_settle_result_payload(
            result=result,
            actor_user_id=actor.account_id,
            evidence_digest=evidence_digest,
        )
        await write_config_audit(
            self._session,
            actor_user_id=actor.account_id,
            resource_type=ADMIN_SETTLE_RESOURCE_TYPE,
            resource_id=call_attempt_id,
            action=ADMIN_SETTLE_RESULT_ACTION,
            before=None,
            after=payload,
            tenant_id=tenant_id,
            source_ip=actor.source_ip,
            audit_id=audit_id,
            ignore_conflict=True,
        )
        await self._session.commit()
        row = await self._session.get(ConfigAuditLog, audit_id)
        self._require_result_row(
            row,
            tenant_id=tenant_id,
            actor_id=actor.account_id,
            call_attempt_id=call_attempt_id,
            payload=payload,
        )
        await self._session.commit()

    @staticmethod
    def _require_audit_row(
        row: ConfigAuditLog | None,
        *,
        tenant_id: str,
        actor_id: uuid.UUID,
        call_attempt_id: uuid.UUID,
        action: str,
        payload: Mapping[str, Any],
    ) -> None:
        if row is None:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        stored = row.after_json if isinstance(row.after_json, dict) else None
        checks = (
            row.is_deleted is False,
            row.tenant_id == tenant_id,
            row.actor_user_id == actor_id,
            row.resource_type == ADMIN_SETTLE_RESOURCE_TYPE,
            row.resource_id == call_attempt_id,
            row.action == action,
            stored == payload,
        )
        if not all(checks):
            raise AppError(ErrorCode.COMMON_CONFLICT)

    @staticmethod
    def _require_result_row(
        row: ConfigAuditLog | None,
        *,
        tenant_id: str,
        actor_id: uuid.UUID,
        call_attempt_id: uuid.UUID,
        payload: Mapping[str, Any],
    ) -> None:
        if row is None:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        stored = row.after_json if isinstance(row.after_json, dict) else None
        binding_keys = (
            "action_id",
            "operation",
            "call_attempt_id",
            "actor_user_id",
            "evidence_digest",
            "state",
            "outcome",
            "usage",
        )
        checks = (
            row.is_deleted is False,
            row.tenant_id == tenant_id,
            row.actor_user_id == actor_id,
            row.resource_type == ADMIN_SETTLE_RESOURCE_TYPE,
            row.resource_id == call_attempt_id,
            row.action == ADMIN_SETTLE_RESULT_ACTION,
            stored is not None,
            all(stored.get(key) == payload.get(key) for key in binding_keys) if stored else False,
        )
        if not all(checks):
            raise AppError(ErrorCode.COMMON_CONFLICT)


__all__ = [
    "ADMIN_SETTLE_PATH",
    "ModelControlAdminService",
    "RuntimeModelControlAdminClient",
]
