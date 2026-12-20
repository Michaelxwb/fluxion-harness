"""模型池分配器：冻结成员引用交给 Redis RESERVE 原子完成选择、调度计数与容量预占。

旧 PG 调度/容量表已删除：本模块只保留策略身份（`policy_hash`）、冻结成员候选 DTO 与
到 `ModelControlService` 的薄适配；不复制额度/窗口判定，也不在锁外读旧配置。
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts.model_control import ReservationRouting
from muad_contracts.model_pool import (
    ModelCallOwner,
    ModelCapacityReservationRequest,
)
from muad_logging import get_logger

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.model_config_reader import MemberRef
from ..metrics import MODEL_CALL_SECONDS, record_latency
from .model_capacity_service import ModelCapacityService, PoolLockGate

logger = get_logger(__name__)

DEFER_REASON_CAPACITY = "NO_CAPACITY"
DEFER_REASON_WORKLOAD = "WORKLOAD_SHARE"
WorkloadName = Literal["INTERACTIVE", "BACKGROUND", "PROBE"]


@dataclass(frozen=True, slots=True)
class ModelDispatchPolicy:
    """一次 Run/job 冻结的调度策略版本（policy_hash 由其字段唯一确定）。"""

    dispatch_epoch_sec: int
    interactive_weight: int
    background_weight: int
    aging_interval_sec: int
    policy_hash: str

    @classmethod
    def frozen(
        cls,
        *,
        dispatch_epoch_sec: int,
        interactive_weight: int,
        background_weight: int,
        aging_interval_sec: int,
    ) -> ModelDispatchPolicy:
        return cls(
            dispatch_epoch_sec=dispatch_epoch_sec,
            interactive_weight=interactive_weight,
            background_weight=background_weight,
            aging_interval_sec=aging_interval_sec,
            policy_hash=dispatch_policy_hash(
                dispatch_epoch_sec=dispatch_epoch_sec,
                interactive_weight=interactive_weight,
                background_weight=background_weight,
                aging_interval_sec=aging_interval_sec,
            ),
        )


def dispatch_policy_hash(
    *,
    dispatch_epoch_sec: int,
    interactive_weight: int,
    background_weight: int,
    aging_interval_sec: int,
) -> str:
    canonical = json.dumps(
        {
            "dispatch_epoch_sec": dispatch_epoch_sec,
            "interactive_weight": interactive_weight,
            "background_weight": background_weight,
            "aging_interval_sec": aging_interval_sec,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(f"muad:model-dispatch-policy:v1:{canonical}".encode()).hexdigest()


def dispatch_epoch_for(now: datetime, epoch_sec: int) -> int:
    return int(now.timestamp()) // epoch_sec


@dataclass(frozen=True, slots=True)
class ModelMemberCandidate:
    """一名冻结成员的非密钥元信息（权重随 Run 冻结）。"""

    deployment_id: uuid.UUID
    credential_id: uuid.UUID
    credential_revision: int
    key_resource_id: uuid.UUID
    quota_group_id: uuid.UUID | None
    weight: int

    def ref(self) -> MemberRef:
        return MemberRef(
            deployment_id=self.deployment_id,
            credential_id=self.credential_id,
            weight=self.weight,
        )


@dataclass(frozen=True, slots=True)
class ModelAllocationRequest:
    call_attempt_id: uuid.UUID
    owner: ModelCallOwner
    workload: WorkloadName
    deadline_at: datetime
    reserved_tokens: int
    wait_since: datetime


@dataclass(slots=True)
class ModelAllocation:
    """调度结果：选中成员冻结身份 + 真实租约事实 + routing 上下文。"""

    reservation_id: uuid.UUID
    call_attempt_id: uuid.UUID
    lease_epoch: int
    lease_owner: str
    state: str
    issued_at: datetime
    lease_until: datetime
    reserved_tokens: int
    reused: bool
    member: ModelMemberCandidate
    policy_hash: str
    dispatch_epoch: int | None = None
    dispatch_count: int | None = None
    routing: ReservationRouting | None = None


def _require_policy(policy: ModelDispatchPolicy) -> None:
    if min(
        policy.dispatch_epoch_sec,
        policy.interactive_weight,
        policy.background_weight,
        policy.aging_interval_sec,
    ) <= 0:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    expected = dispatch_policy_hash(
        dispatch_epoch_sec=policy.dispatch_epoch_sec,
        interactive_weight=policy.interactive_weight,
        background_weight=policy.background_weight,
        aging_interval_sec=policy.aging_interval_sec,
    )
    if policy.policy_hash != expected:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)


def _frozen_refs(candidates: Any) -> list[MemberRef]:
    refs: list[MemberRef] = []
    for candidate in candidates:
        if isinstance(candidate, MemberRef):
            refs.append(candidate)
        else:
            refs.append(candidate.ref())
    return refs


def _member_for(
    candidates: Any, routing: ReservationRouting, weight: int
) -> ModelMemberCandidate:
    for candidate in candidates:
        if (
            candidate.deployment_id == routing.deployment_id
            and candidate.credential_id == routing.credential_id
        ):
            return ModelMemberCandidate(
                deployment_id=routing.deployment_id,
                credential_id=routing.credential_id,
                credential_revision=routing.credential_revision,
                key_resource_id=routing.key_resource_id,
                quota_group_id=routing.quota_group_id,
                weight=int(getattr(candidate, "weight", weight)),
            )
    raise AppError(ErrorCode.MODEL_CALL_LEASE_LOST)


class ModelAllocator:
    """冻结成员 → ModelControlService.reserve（配置锁 + RESERVE Lua + evidence）。"""

    def __init__(
        self,
        session_factory_provider: SessionFactoryProvider,
        *,
        capacity: ModelCapacityService | None = None,
        gate: PoolLockGate | None = None,
        store_factory: Any | None = None,
    ) -> None:
        del store_factory
        self._session_factory_provider = session_factory_provider
        self._capacity = capacity or ModelCapacityService(session_factory_provider, gate=gate)
        self._gate = gate or self._capacity.gate

    @property
    def gate(self) -> PoolLockGate:
        return self._gate

    async def allocate(
        self,
        *,
        tenant_id: str,
        lease_owner: str,
        model_id: uuid.UUID,
        request: ModelAllocationRequest,
        candidates: Any,
        policy: ModelDispatchPolicy,
    ) -> ModelAllocation:
        _require_policy(policy)
        refs = _frozen_refs(candidates)
        if not refs:
            raise AppError(ErrorCode.CREDENTIAL_MISSING)
        first = refs[0]
        reserve_request = ModelCapacityReservationRequest(
            call_attempt_id=request.call_attempt_id,
            model_id=model_id,
            deployment_id=first.deployment_id,
            credential_id=first.credential_id,
            credential_revision=1,
            key_resource_id=uuid.uuid4(),
            quota_group_id=None,
            owner=request.owner,
            workload=request.workload,
            deadline_at=request.deadline_at,
            reserved_tokens=request.reserved_tokens,
        )
        started = time.monotonic()
        reservation = await self._capacity.reserve(
            tenant_id=tenant_id,
            lease_owner=lease_owner,
            request=reserve_request,
            candidates=refs,
            policy=policy,
            wait_since=request.wait_since,
        )
        routing = reservation.routing
        if routing is None:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        weight = next(
            (
                candidate.weight
                for candidate in candidates
                if candidate.deployment_id == routing.deployment_id
            ),
            1,
        )
        try:
            member = _member_for(candidates, routing, weight)
        except AppError:
            if not reservation.reused:
                await self._capacity.release_unsent(
                    tenant_id=tenant_id,
                    call_attempt_id=reservation.call_attempt_id,
                    epoch=reservation.epoch,
                    lease_owner=reservation.lease_owner,
                    routing=routing,
                )
            raise
        record_latency(MODEL_CALL_SECONDS, time.monotonic() - started, {"stage": "select"})
        return ModelAllocation(
            reservation_id=reservation.reservation_id,
            call_attempt_id=reservation.call_attempt_id,
            lease_epoch=reservation.epoch,
            lease_owner=reservation.lease_owner,
            state=reservation.state,
            issued_at=reservation.issued_at,
            lease_until=reservation.lease_until,
            reserved_tokens=reservation.reserved_tokens,
            reused=reservation.reused,
            member=member,
            policy_hash=policy.policy_hash,
            dispatch_epoch=reservation.dispatch_epoch,
            dispatch_count=reservation.dispatch_count,
            routing=routing,
        )


__all__ = [
    "DEFER_REASON_CAPACITY",
    "DEFER_REASON_WORKLOAD",
    "ModelAllocation",
    "ModelAllocationRequest",
    "ModelAllocator",
    "ModelDispatchPolicy",
    "ModelMemberCandidate",
    "dispatch_epoch_for",
    "dispatch_policy_hash",
]
