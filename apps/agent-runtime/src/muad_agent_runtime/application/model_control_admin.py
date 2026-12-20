"""受信 API-30：UNKNOWN 管理结算的 PG 条件终态更新与 Redis SETTLE 幂等（TASK-010）。

授权事实先由 Console 写入 `control.config_audit_log` 并提交；本服务在同一 PG 事务内
校验租户/actor/attempt/操作/证据摘要/override 与授权行一致，仅对 `state=UNKNOWN`
证据做条件 `UPDATE ... RETURNING` 提交终态，再按已提交 outcome/usage 执行 Redis
SETTLE。幂等重放只接受同结果（且由同一授权事实落定）的终态；失败显式上抛。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any, cast

import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common import process_settings
from muad_contracts.model_control import (
    ADMIN_SETTLE_AUTHORIZE_ACTION,
    ADMIN_SETTLE_OPERATION,
    ADMIN_SETTLE_RESOURCE_TYPE,
    ModelControlAdminSettlementRequest,
    ModelControlAdminSettlementResult,
    ModelControlRetention,
    ReservationRouting,
    admin_settle_authorization_audit_id,
    admin_settle_authorization_payload,
    admin_settle_evidence_digest,
)
from muad_contracts.model_pool import ModelTokenUsage
from muad_logging import get_logger
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.model_call_evidence import (
    AdminEvidenceSettlement,
    EvidenceRecord,
    EvidenceRejected,
    ModelCallEvidenceStore,
)
from ..infrastructure.model_control_store import (
    ModelControlRedisStore,
    ModelControlRejected,
    ModelControlUnavailable,
)
from .model_capacity_service import default_model_control_store

logger = get_logger(__name__)
_ZERO_POLICY_HASH = "0" * 64

_AUTH_SQL = sa.text(
    "SELECT id, tenant_id, actor_user_id, resource_type, resource_id, action,"
    " after_json::text AS after_json, create_time"
    " FROM control.config_audit_log"
    " WHERE id = :id AND is_deleted = false"
)


def _as_uuid(value: Any) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _ms(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return int(value.timestamp() * 1000)


def _routing_from_record(record: EvidenceRecord) -> ReservationRouting:
    return ReservationRouting(
        call_attempt_id=record.call_attempt_id,
        reservation_id=record.reservation_id,
        owner_type=cast(Any, record.owner_type),
        owner_id=record.owner_id,
        workload=cast(Any, record.workload),
        model_id=record.model_id,
        policy_hash=_ZERO_POLICY_HASH,
        deployment_id=record.deployment_id,
        credential_id=record.credential_id,
        credential_revision=record.credential_revision,
        key_resource_id=record.key_resource_id,
        quota_group_id=record.quota_group_id,
        task_actor_user_id=record.task_actor_user_id,
        task_execution_id=(
            record.owner_id if record.owner_type == "TASK" else None
        ),
    )


def _record_usage(record: EvidenceRecord) -> ModelTokenUsage | None:
    if record.input_tokens is None and record.output_tokens is None:
        return None
    return ModelTokenUsage(
        input_tokens=int(record.input_tokens or 0),
        output_tokens=int(record.output_tokens or 0),
    )


def _require_settlement_authority(request: ModelControlAdminSettlementRequest) -> None:
    if request.admin_override:
        if request.override_reason is None or not request.override_reason.strip():
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    elif request.override_reason is not None:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    if request.outcome == "NOT_SENT":
        if request.usage is not None or request.remote_completion is not None:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        if not request.admin_override:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    elif request.outcome == "ADMIN_SETTLED":
        if request.remote_completion is not None or not request.admin_override:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    elif request.remote_completion is None and not request.admin_override:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)


def _map_evidence_error(exc: EvidenceRejected) -> AppError:
    if exc.reason == "EVIDENCE_NOT_FOUND":
        return AppError(ErrorCode.COMMON_NOT_FOUND)
    if exc.reason in {
        "EVIDENCE_CONFLICT",
        "EVIDENCE_STATE_CONFLICT",
        "EVIDENCE_IDENTITY_MISMATCH",
        "EVIDENCE_OWNER_MISMATCH",
        "EVIDENCE_EPOCH_MISMATCH",
    }:
        return AppError(ErrorCode.MODEL_CALL_LEASE_LOST)
    if exc.reason == "EVIDENCE_INVALID":
        return AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    return AppError(ErrorCode.COMMON_INTERNAL_ERROR)


def _map_control_error(exc: ModelControlRejected | ModelControlUnavailable) -> AppError:
    if isinstance(exc, ModelControlUnavailable):
        return AppError(ErrorCode.MODEL_CAPACITY_UNAVAILABLE)
    try:
        code = ErrorCode(exc.business_code)
    except ValueError:
        code = ErrorCode.COMMON_INTERNAL_ERROR
    return AppError(code)


class ModelControlAdminService:
    """API-30 受信管理结算服务（PG-first，随后 Redis SETTLE）。"""

    def __init__(
        self,
        session_factory_provider: SessionFactoryProvider,
        *,
        redis_store: ModelControlRedisStore | None = None,
        retention: ModelControlRetention | None = None,
    ) -> None:
        settings = process_settings()
        self._sessions = session_factory_provider
        self._redis_store = redis_store
        self._retention = retention or ModelControlRetention(
            tombstone_min_retention_ms=settings.model_control_tombstone_min_retention_ms,
            settlement_grace_ms=settings.model_control_settlement_grace_ms,
        )

    def _store(self) -> ModelControlRedisStore:
        if self._redis_store is not None:
            return self._redis_store
        return default_model_control_store()

    async def settle_unknown(
        self,
        *,
        tenant_id: str,
        call_attempt_id: uuid.UUID,
        request: ModelControlAdminSettlementRequest,
    ) -> ModelControlAdminSettlementResult:
        self._require_request_binding(call_attempt_id, request)
        try:
            settlement = await self._settle_pg(
                tenant_id=tenant_id,
                call_attempt_id=call_attempt_id,
                request=request,
            )
        except EvidenceRejected as exc:
            raise _map_evidence_error(exc) from exc
        record = settlement.record
        usage = _record_usage(record)
        released = await self._settle_redis(
            tenant_id=tenant_id,
            record=record,
            usage=usage,
        )
        return self._result(
            request=request,
            record=record,
            usage=usage,
            released=released,
            idempotent=settlement.idempotent,
        )

    @staticmethod
    def _require_request_binding(
        call_attempt_id: uuid.UUID,
        request: ModelControlAdminSettlementRequest,
    ) -> None:
        if request.operation != ADMIN_SETTLE_OPERATION:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
        _require_settlement_authority(request)
        digest = admin_settle_evidence_digest(
            call_attempt_id=call_attempt_id,
            outcome=request.outcome,
            usage=request.usage,
            remote_completion=request.remote_completion,
            admin_override=request.admin_override,
            override_reason=request.override_reason,
        )
        if digest != request.evidence_digest:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)

    async def _settle_pg(
        self,
        *,
        tenant_id: str,
        call_attempt_id: uuid.UUID,
        request: ModelControlAdminSettlementRequest,
    ) -> AdminEvidenceSettlement:
        expected = admin_settle_authorization_payload(
            action_id=request.action_id,
            call_attempt_id=call_attempt_id,
            actor_user_id=request.actor_user_id,
            evidence_digest=request.evidence_digest,
            outcome=request.outcome,
            usage=request.usage,
            remote_completion=request.remote_completion,
            admin_override=request.admin_override,
            override_reason=request.override_reason,
        )
        auth_id = admin_settle_authorization_audit_id(tenant_id, request.action_id)
        async with self._sessions()() as session:
            async with session.begin():
                authorized_at = await self._load_authorization(
                    session,
                    auth_id=auth_id,
                    tenant_id=tenant_id,
                    call_attempt_id=call_attempt_id,
                    request=request,
                    expected=expected,
                )
                store = ModelCallEvidenceStore(retention=self._retention)
                return await store.settle_admin(
                    session,
                    tenant_id=tenant_id,
                    call_attempt_id=call_attempt_id,
                    outcome=str(request.outcome),
                    usage=request.usage,
                    authorized_at=authorized_at,
                )

    @staticmethod
    async def _load_authorization(
        session: AsyncSession,
        *,
        auth_id: uuid.UUID,
        tenant_id: str,
        call_attempt_id: uuid.UUID,
        request: ModelControlAdminSettlementRequest,
        expected: dict[str, Any],
    ) -> datetime:
        row = (await session.execute(_AUTH_SQL, {"id": auth_id})).mappings().one_or_none()
        if row is None:
            raise AppError(ErrorCode.FORBIDDEN)
        try:
            stored = json.loads(str(row["after_json"]))
        except (TypeError, ValueError) as exc:
            raise AppError(ErrorCode.COMMON_CONFLICT) from exc
        if not isinstance(stored, dict):
            raise AppError(ErrorCode.COMMON_CONFLICT)
        created = row["create_time"]
        if not isinstance(created, datetime) or created.tzinfo is None:
            raise AppError(ErrorCode.COMMON_CONFLICT)
        checks = (
            _as_uuid(row["id"]) == auth_id,
            str(row["tenant_id"]) == tenant_id,
            _as_uuid(row["actor_user_id"]) == request.actor_user_id,
            str(row["resource_type"]) == ADMIN_SETTLE_RESOURCE_TYPE,
            _as_uuid(row["resource_id"]) == call_attempt_id,
            str(row["action"]) == ADMIN_SETTLE_AUTHORIZE_ACTION,
            stored == expected,
        )
        if not all(checks):
            raise AppError(ErrorCode.COMMON_CONFLICT)
        return created

    async def _settle_redis(
        self,
        *,
        tenant_id: str,
        record: EvidenceRecord,
        usage: ModelTokenUsage | None,
    ) -> bool:
        if record.settled_at is None or record.retention_until is None:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        try:
            settled = await self._store().settle(
                tenant_id,
                call_attempt_id=record.call_attempt_id,
                epoch=record.epoch,
                lease_owner=record.lease_owner,
                outcome=str(record.outcome),
                usage=usage,
                trusted_evidence=True,
                retention_until_ms=_ms(record.retention_until),
                routing=_routing_from_record(record),
            )
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            logger.warning(
                "model_control_admin_redis_settle_failed",
                extra={
                    "attempt_id": str(record.call_attempt_id),
                    "error_type": type(exc).__name__,
                },
            )
            raise _map_control_error(exc) from exc
        if settled.state != "SETTLED":
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        return bool(settled.released)

    @staticmethod
    def _result(
        *,
        request: ModelControlAdminSettlementRequest,
        record: EvidenceRecord,
        usage: ModelTokenUsage | None,
        released: bool,
        idempotent: bool,
    ) -> ModelControlAdminSettlementResult:
        if record.settled_at is None or record.retention_until is None:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        return ModelControlAdminSettlementResult(
            action_id=request.action_id,
            call_attempt_id=record.call_attempt_id,
            outcome=cast(Any, record.outcome),
            usage=usage,
            settled_at=record.settled_at,
            retention_until=record.retention_until,
            released=released,
            idempotent=idempotent,
        )


__all__ = ["ModelControlAdminService"]
