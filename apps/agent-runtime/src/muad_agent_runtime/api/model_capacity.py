"""模型容量受信入口 API-17（Console 探针）与 API-29（定时任务 Worker）。

两条入口只有 owner 身份与路由守卫不同，预占/续租/结算都走同一个
`ModelControlService`：reserve 在短 PG 事务持配置 `FOR SHARE` 并提交最小 evidence；
renew 只读 Redis routing + 1 次 Lua（≤2 RTT、零 PG evidence）；settle 先 PG 条件
校验/提交终态 evidence 后 Redis SETTLE（≤2 RTT）。线协议路径/DTO/错误码保持不变。
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, Header, Request
from muad_api import ApiResponse, ok
from muad_api.error_codes import ErrorCode
from muad_api.errors import AppError
from muad_api.security import require_internal_service
from muad_contracts import (
    ModelAttemptFact,
    TaskAttemptCheck,
    TaskCallSettlement,
    TaskCapacityGrant,
    TaskCapacityRelease,
    TaskCapacityReservationRequest,
    TaskCapacitySelection,
    TaskLeaseRenewal,
)
from muad_contracts.model_control import (
    ModelControlAdminSettlementRequest,
    ModelControlAdminSettlementResult,
    ReservationRouting,
)
from muad_contracts.model_pool import (
    ModelCallSettlement,
    ProbeCallSettlement,
    ProbeCapacityGrant,
    ProbeCapacityRelease,
    ProbeCapacityRequest,
    ProbeLeaseRenewal,
    TaskCallOwner,
)

from ..application.model_capacity_service import (
    PROBE_LEASE_OWNER,
    TASK_LEASE_OWNER_PREFIX,
    CapacityReservation,
    ModelCapacityService,
)
from ..application.model_control_admin import ModelControlAdminService
from ..infrastructure.db import SessionFactoryProvider, get_session_factory
from .deps import TenantDep

router = APIRouter(
    prefix="/internal/model-capacity",
    tags=["model-capacity"],
    dependencies=[Depends(require_internal_service)],
)

ReleaseState = Literal["ACTIVE", "UNKNOWN", "SETTLED"]


def _release_state(state: str) -> ReleaseState:
    if state not in ("ACTIVE", "UNKNOWN", "SETTLED"):
        raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
    return cast(ReleaseState, state)


def _grant(reservation: CapacityReservation) -> ProbeCapacityGrant:
    return ProbeCapacityGrant(
        reservation_id=reservation.reservation_id,
        epoch=reservation.epoch,
        lease_until=reservation.lease_until,
    )


def _require_probe_routing(routing: ReservationRouting | None) -> ReservationRouting:
    if (
        routing is None
        or routing.owner_type != "PROBE"
        or routing.workload != "PROBE"
    ):
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    return routing


def _require_task_routing(routing: ReservationRouting | None) -> ReservationRouting:
    if (
        routing is None
        or routing.owner_type != "TASK"
        or routing.workload != "BACKGROUND"
        or routing.task_execution_id is None
    ):
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    return routing


class ProbeCapacityPort:
    """API-17 的受信适配层：只服务 PROBE 归属，线协议不暴露内部计量身份。"""

    def __init__(
        self, session_factory_provider: SessionFactoryProvider, service: ModelCapacityService
    ) -> None:
        del session_factory_provider
        self._service = service

    async def reserve(self, *, tenant_id: str, request: ProbeCapacityRequest) -> ProbeCapacityGrant:
        reservation = await self._service.reserve_probe(
            tenant_id=tenant_id,
            probe_id=request.probe_id,
            model_id=request.model_id,
            credential_id=request.credential_id,
            call_attempt_id=request.attempt_id,
            deadline_at=request.deadline_at,
            reserved_tokens=request.reserved_tokens,
        )
        return _grant(reservation)

    async def renew(
        self, *, tenant_id: str, reservation_id: uuid.UUID, body: ProbeLeaseRenewal
    ) -> ProbeCapacityGrant:
        routing = _require_probe_routing(
            await self._service.routing_for_reservation(tenant_id, reservation_id)
        )
        renewal = await self._service.renew(
            tenant_id=tenant_id,
            call_attempt_id=routing.call_attempt_id,
            epoch=body.epoch,
            lease_owner=PROBE_LEASE_OWNER,
            deadline_at=body.deadline_at,
            routing=routing,
        )
        return ProbeCapacityGrant(
            reservation_id=renewal.reservation_id,
            epoch=renewal.epoch,
            lease_until=renewal.lease_until,
        )

    async def settle(
        self, *, tenant_id: str, reservation_id: uuid.UUID, body: ProbeCallSettlement
    ) -> ProbeCapacityRelease:
        routing = _require_probe_routing(
            await self._service.routing_for_reservation(tenant_id, reservation_id)
        )
        release = await self._service.settle(
            tenant_id=tenant_id,
            call_attempt_id=routing.call_attempt_id,
            settlement=ModelCallSettlement(
                epoch=body.epoch,
                lease_owner=PROBE_LEASE_OWNER,
                outcome=body.outcome,
                usage=body.usage,
                remote_completion=body.remote_completion,
            ),
            routing=routing,
        )
        return ProbeCapacityRelease(
            reservation_id=release.reservation_id,
            state=_release_state(release.state),
            released=release.released,
        )


def get_probe_capacity_port() -> ProbeCapacityPort:
    factory = get_session_factory
    return ProbeCapacityPort(factory, ModelCapacityService(factory))


ProbeCapacityPortDep = Annotated[ProbeCapacityPort, Depends(get_probe_capacity_port)]


@router.post("/reservations")
async def reserve_probe(
    body: ProbeCapacityRequest,
    request: Request,
    tenant: TenantDep,
    port: ProbeCapacityPortDep,
) -> ApiResponse[ProbeCapacityGrant]:
    grant = await port.reserve(tenant_id=tenant, request=body)
    return ok(request.app.state.message_catalog, grant)


@router.post("/reservations/{reservation_id}/renew")
async def renew_probe(
    reservation_id: uuid.UUID,
    body: ProbeLeaseRenewal,
    request: Request,
    tenant: TenantDep,
    port: ProbeCapacityPortDep,
) -> ApiResponse[ProbeCapacityGrant]:
    grant = await port.renew(tenant_id=tenant, reservation_id=reservation_id, body=body)
    return ok(request.app.state.message_catalog, grant)


@router.post("/reservations/{reservation_id}/settle")
async def settle_probe(
    reservation_id: uuid.UUID,
    body: ProbeCallSettlement,
    request: Request,
    tenant: TenantDep,
    port: ProbeCapacityPortDep,
) -> ApiResponse[ProbeCapacityRelease]:
    release = await port.settle(tenant_id=tenant, reservation_id=reservation_id, body=body)
    return ok(request.app.state.message_catalog, release)


def task_lease_owner(task_execution_id: uuid.UUID) -> str:
    return f"{TASK_LEASE_OWNER_PREFIX}{task_execution_id}"


def require_actor_user_id(
    x_actor_user_id: Annotated[str | None, Header()] = None,
) -> uuid.UUID:
    if x_actor_user_id is None:
        raise AppError(ErrorCode.TASK_ACCESS_DENIED)
    try:
        return uuid.UUID(x_actor_user_id)
    except ValueError as exc:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from exc


ActorDep = Annotated[uuid.UUID, Depends(require_actor_user_id)]


class TaskCapacityPort:
    """API-29 受信适配层：预占与恢复核实复核 Task 归属；存量收口按冻结 actor。"""

    def __init__(
        self, session_factory_provider: SessionFactoryProvider, service: ModelCapacityService
    ) -> None:
        del session_factory_provider
        self._service = service

    async def reserve(
        self,
        *,
        tenant_id: str,
        actor_user_id: uuid.UUID,
        request: TaskCapacityReservationRequest,
    ) -> TaskCapacitySelection:
        reservation = await self._service.reserve_task(
            tenant_id=tenant_id, actor_user_id=actor_user_id, request=request,
        )
        routing = reservation.routing
        if reservation.reused or routing is None:
            raise AppError(ErrorCode.MODEL_CALL_OUTCOME_UNKNOWN)
        return TaskCapacitySelection(
            member_index=next(
                i for i, member in enumerate(request.members) if member.deployment_id == routing.deployment_id
            ),
            reservation_id=reservation.reservation_id,
            epoch=reservation.epoch,
            lease_until=reservation.lease_until,
        )

    async def verify(
        self, *, tenant_id: str, actor_user_id: uuid.UUID, request: TaskAttemptCheck,
    ) -> dict[uuid.UUID, ModelAttemptFact]:
        return await self._service.verify_attempts(
            tenant_id=tenant_id, actor_user_id=actor_user_id, attempts=request.attempts,
            owner=TaskCallOwner(task_execution_id=request.owner.task_execution_id),
        )

    async def renew(
        self,
        *,
        tenant_id: str,
        actor_user_id: uuid.UUID,
        reservation_id: uuid.UUID,
        body: TaskLeaseRenewal,
    ) -> TaskCapacityGrant:
        routing = _require_task_routing(
            await self._service.routing_for_reservation(tenant_id, reservation_id)
        )
        if routing.task_actor_user_id != actor_user_id:
            raise AppError(ErrorCode.TASK_ACCESS_DENIED)
        renewal = await self._service.renew(
            tenant_id=tenant_id,
            call_attempt_id=routing.call_attempt_id,
            epoch=body.epoch,
            lease_owner=task_lease_owner(cast(uuid.UUID, routing.task_execution_id)),
            deadline_at=body.deadline_at,
            routing=routing,
        )
        return TaskCapacityGrant(
            reservation_id=renewal.reservation_id,
            epoch=renewal.epoch,
            lease_until=renewal.lease_until,
        )

    async def settle(
        self,
        *,
        tenant_id: str,
        actor_user_id: uuid.UUID,
        reservation_id: uuid.UUID,
        body: TaskCallSettlement,
    ) -> TaskCapacityRelease:
        routing = _require_task_routing(
            await self._service.routing_for_reservation(tenant_id, reservation_id)
        )
        if routing.task_actor_user_id != actor_user_id:
            raise AppError(ErrorCode.TASK_ACCESS_DENIED)
        release = await self._service.settle(
            tenant_id=tenant_id,
            call_attempt_id=routing.call_attempt_id,
            settlement=ModelCallSettlement(
                epoch=body.epoch,
                lease_owner=task_lease_owner(cast(uuid.UUID, routing.task_execution_id)),
                outcome=body.outcome,
                usage=body.usage,
                remote_completion=body.remote_completion,
            ),
            routing=routing,
        )
        return TaskCapacityRelease(
            reservation_id=release.reservation_id,
            state=_release_state(release.state),
            released=release.released,
        )


def get_task_capacity_port() -> TaskCapacityPort:
    factory = get_session_factory
    return TaskCapacityPort(factory, ModelCapacityService(factory))


TaskCapacityPortDep = Annotated[TaskCapacityPort, Depends(get_task_capacity_port)]


@router.post("/task-reservations")
async def reserve_task(
    body: TaskCapacityReservationRequest,
    request: Request,
    tenant: TenantDep,
    actor: ActorDep,
    port: TaskCapacityPortDep,
) -> ApiResponse[TaskCapacitySelection]:
    grant = await port.reserve(tenant_id=tenant, actor_user_id=actor, request=body)
    return ok(request.app.state.message_catalog, grant)


@router.post("/task-reservations/verify")
async def verify_task_attempts(
    body: TaskAttemptCheck, request: Request, tenant: TenantDep, actor: ActorDep, port: TaskCapacityPortDep,
) -> ApiResponse[dict[uuid.UUID, ModelAttemptFact]]:
    facts = await port.verify(tenant_id=tenant, actor_user_id=actor, request=body)
    return ok(request.app.state.message_catalog, facts)


@router.post("/task-reservations/{reservation_id}/renew")
async def renew_task(
    reservation_id: uuid.UUID,
    body: TaskLeaseRenewal,
    request: Request,
    tenant: TenantDep,
    actor: ActorDep,
    port: TaskCapacityPortDep,
) -> ApiResponse[TaskCapacityGrant]:
    grant = await port.renew(
        tenant_id=tenant, actor_user_id=actor, reservation_id=reservation_id, body=body
    )
    return ok(request.app.state.message_catalog, grant)


@router.post("/task-reservations/{reservation_id}/settle")
async def settle_task(
    reservation_id: uuid.UUID,
    body: TaskCallSettlement,
    request: Request,
    tenant: TenantDep,
    actor: ActorDep,
    port: TaskCapacityPortDep,
) -> ApiResponse[TaskCapacityRelease]:
    release = await port.settle(
        tenant_id=tenant, actor_user_id=actor, reservation_id=reservation_id, body=body
    )
    return ok(request.app.state.message_catalog, release)

def get_model_control_admin_service() -> ModelControlAdminService:
    factory = get_session_factory
    return ModelControlAdminService(factory)


ModelControlAdminServiceDep = Annotated[
    ModelControlAdminService, Depends(get_model_control_admin_service)
]


@router.post("/admin/unknown/{call_attempt_id}/settle")
async def settle_unknown_admin(
    call_attempt_id: uuid.UUID,
    body: ModelControlAdminSettlementRequest,
    request: Request,
    tenant: TenantDep,
    service: ModelControlAdminServiceDep,
) -> ApiResponse[ModelControlAdminSettlementResult]:
    """API-30：Console 授权审计先提交，Runtime 校验授权事实后 PG 终态→Redis SETTLE。"""
    result = await service.settle_unknown(
        tenant_id=tenant, call_attempt_id=call_attempt_id, request=body
    )
    return ok(request.app.state.message_catalog, result)

