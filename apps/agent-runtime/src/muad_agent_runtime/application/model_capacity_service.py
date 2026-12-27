"""模型调用实时控制：Redis Lua 容量/租约 + 精简 PG 执行证据（TASK-007）。

正常路径预算：reserve = 1 个 PG 配置 `FOR SHARE` 短事务（合并读模型/部署/凭据/额度组）
+ 1 次主要 Lua + 同事务 evidence 提交；renew = 0 PG + 1 次 Lua（API 先读 routing ≤2 RTT）；
settle = 1 个 PG 证据终态短事务（可带审计回调）+ 1 次 Lua（API 先读 routing ≤2 RTT）。
PG/Redis 任一失败显式映射为既有业务错误码，绝不静默降级到旧控制表。
"""

from __future__ import annotations

import asyncio
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast

import sqlalchemy as sa
from muad_agent_core.model.reservation import reserve_or_release
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common import process_settings
from muad_common.redis_client import RedisConfigError, create_redis_client
from muad_contracts import TaskCapacityReservationRequest
from muad_contracts.model_control import (
    CapacityReason,
    ModelAttemptFact,
    ModelAttemptRef,
    ModelControlRetention,
    ReservationRouting,
    reservation_id_for,
)
from muad_contracts.model_pool import (
    ModelCallOwner,
    ModelCallSettlement,
    ModelCapacityReservationRequest,
    ModelTokenUsage,
    ProbeCallOwner,
    RunCallOwner,
    TaskCallOwner,
)
from muad_logging import get_logger
from redis.asyncio import BlockingConnectionPool, Redis
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.model_call_evidence import (
    REASON_REPLAY_PENDING,
    EvidenceFinalization,
    EvidenceRecord,
    EvidenceRejected,
    ModelCallEvidenceStore,
)
from ..infrastructure.model_config_reader import (
    MemberRef,
    ModelConfigMissing,
    ModelConfigReader,
)
from ..infrastructure.model_control_store import (
    Candidate,
    ModelControlRedisStore,
    ModelControlRejected,
    ModelControlUnavailable,
    ReserveGrant,
    ReserveSpec,
)
from ..infrastructure.models.runtime import ModelCallEvidence
from ..metrics import (
    MODEL_CALL_SECONDS,
    MODEL_CAPACITY_METRIC,
    MODEL_LEASE_LOST_METRIC,
    MODEL_SETTLEMENT_METRIC,
    record_latency,
    record_outcome,
)
from .async_tools.task_facts import require_task_execution
from .model_completion_evidence import AuditCallback, CompletionEvidenceWriter, CompletionWriteResult

if TYPE_CHECKING:
    from .model_allocator import ModelDispatchPolicy

logger = get_logger(__name__)

QUOTA_WINDOW_SECONDS = 60
INITIAL_LEASE_EPOCH = 1
EXPIRED_SWEEP_LIMIT = 50
EXPIRED_SWEEP_LIMIT_MAX = 200
TERMINAL_TASK_STATUSES = ("COMPLETED", "FAILED", "CANCELLED")
PROBE_LEASE_OWNER = "console-probe"
TASK_LEASE_OWNER_PREFIX = "task:"
DEFAULT_POLICY_VALUES = {
    "dispatch_epoch_sec": 60,
    "interactive_weight": 8,
    "background_weight": 1,
    "aging_interval_sec": 30,
}

SessionResolver = Callable[
    [AsyncSession],
    Awaitable[tuple[ModelCapacityReservationRequest, tuple[Candidate, ...]]],
]


@dataclass(frozen=True, slots=True)
class CapacityReservation:
    reservation_id: uuid.UUID
    call_attempt_id: uuid.UUID
    epoch: int
    lease_owner: str
    state: str
    issued_at: datetime
    lease_until: datetime
    reserved_tokens: int
    reused: bool
    routing: ReservationRouting | None = None
    dispatch_epoch: int | None = None
    dispatch_count: int | None = None


@dataclass(frozen=True, slots=True)
class CapacityRelease:
    reservation_id: uuid.UUID
    call_attempt_id: uuid.UUID
    epoch: int
    state: str
    released: bool


@dataclass(frozen=True, slots=True)
class CapacityRenewal:
    reservation_id: uuid.UUID
    call_attempt_id: uuid.UUID
    epoch: int
    lease_owner: str
    lease_until: datetime
    state: str


class SuccessReplayPending(AppError):
    """PG 已确认本次成功，Redis 槽位仍须按原尝试对账。"""


@dataclass(slots=True)
class _ReserveAttempt:
    """一次 reserve 的中间状态：异常路径据此决定是否释放未提交预占。"""

    grant: ReserveGrant | None = None
    request: ModelCapacityReservationRequest | None = None
    record: EvidenceRecord | None = None
    commit_started: bool = False


class PoolLockGate:
    """限制同时在 PG 短事务上等待的会话数（其余在进程内信号量排队，不占连接）。"""

    def __init__(self, limit: int = 64) -> None:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("pool lock concurrency limit must be a positive int")
        self._limit = limit
        self._semaphore = asyncio.Semaphore(limit)
        self._active = 0
        self._max_concurrency = 0

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        async with self._semaphore:
            self._active += 1
            self._max_concurrency = max(self._max_concurrency, self._active)
            try:
                yield
            finally:
                self._active -= 1


_process_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, PoolLockGate] = (
    weakref.WeakKeyDictionary()
)


def process_pool_lock_gate(limit: int = 64) -> PoolLockGate:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return PoolLockGate(limit)
    gate = _process_gates.get(loop)
    if gate is None or gate.limit != limit:
        gate = PoolLockGate(limit)
        _process_gates[loop] = gate
    return gate


_DEFAULT_STORES: dict[tuple[int, str, str, str], ModelControlRedisStore] = {}


def _create_model_control_client(settings: Any, seeds: str) -> Any:
    seed_list = [item.strip() for item in seeds.split(",") if item.strip()]
    if settings.redis_mode != "standalone":
        return create_redis_client(
            settings.redis_url,
            mode=settings.redis_mode,
            seeds=seed_list,
            decode_responses=True,
            max_connections=settings.redis_max_connections,
        )
    pool = BlockingConnectionPool.from_url(
        settings.redis_url,
        decode_responses=True,
        max_connections=settings.redis_max_connections,
    )
    return Redis(connection_pool=pool)


def default_model_control_store() -> ModelControlRedisStore:
    """进程级共享 Redis 控制 store（按事件循环/连接配置区分，不每请求新建）。"""
    settings = process_settings()
    if not settings.redis_url:
        raise ModelControlUnavailable("redis_not_configured")
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    seeds = str(settings.redis_cluster_seeds or "")
    key = (loop_id, settings.redis_url, str(settings.redis_mode), seeds)
    store = _DEFAULT_STORES.get(key)
    if store is None:
        try:
            client = _create_model_control_client(settings, seeds)
        except (RedisConfigError, ValueError) as exc:
            raise ModelControlUnavailable(type(exc).__name__) from exc
        store = ModelControlRedisStore(cast(Any, client))
        _DEFAULT_STORES[key] = store
    return store


def _ms(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return int(value.timestamp() * 1000)


def _dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC)


def _default_policy() -> ModelDispatchPolicy:
    from .model_allocator import ModelDispatchPolicy

    return ModelDispatchPolicy.frozen(**DEFAULT_POLICY_VALUES)


def _owner_id(owner: ModelCallOwner) -> uuid.UUID:
    if isinstance(owner, RunCallOwner):
        return owner.run_id
    if isinstance(owner, ProbeCallOwner):
        return owner.probe_id
    if isinstance(owner, TaskCallOwner):
        return owner.task_execution_id
    return owner.memory_job_id


def _owner_ref(owner: ModelCallOwner) -> uuid.UUID:
    return _owner_id(owner)


def _map_control_error(exc: BaseException) -> AppError:
    if isinstance(exc, ModelControlRejected):
        raw = exc.business_code
    else:
        raw = str(ErrorCode.MODEL_CAPACITY_UNAVAILABLE)
    try:
        code = ErrorCode(raw)
    except ValueError:
        code = ErrorCode.COMMON_INTERNAL_ERROR
    if code == ErrorCode.MODEL_CAPACITY_UNAVAILABLE:
        reason = CapacityReason.CONTROL_UNAVAILABLE
        if isinstance(exc, ModelControlRejected):
            reason = CapacityReason.parse(exc.reason if exc.code == code else exc.code)
        return AppError(code, data={"reason": reason.value})
    return AppError(code)


def _map_evidence_error(exc: EvidenceRejected) -> AppError:
    reason = exc.reason
    if reason == "EVIDENCE_REPLAY_PENDING":
        return AppError(
            ErrorCode.MODEL_CAPACITY_UNAVAILABLE, data={"reason": CapacityReason.EVIDENCE_PENDING.value},
        )
    if reason == "EVIDENCE_NOT_FOUND":
        return AppError(ErrorCode.COMMON_NOT_FOUND)
    if reason == "EVIDENCE_DEADLINE_EXPIRED":
        return AppError(ErrorCode.MODEL_WAIT_TIMEOUT)
    if reason == "EVIDENCE_NOT_SENT_REJECTED":
        return AppError(ErrorCode.MODEL_CALL_OUTCOME_UNKNOWN)
    if reason == "EVIDENCE_ACTOR_MISMATCH":
        return AppError(ErrorCode.TASK_ACCESS_DENIED)
    if reason in {
        "EVIDENCE_OWNER_MISMATCH",
        "EVIDENCE_EPOCH_MISMATCH",
        "EVIDENCE_CONFLICT",
        "EVIDENCE_STATE_CONFLICT",
        "EVIDENCE_DEADLINE_CHANGED",
        "EVIDENCE_IDENTITY_MISMATCH",
    }:
        return AppError(ErrorCode.MODEL_CALL_LEASE_LOST)
    if reason == "EVIDENCE_COMPLETION_REQUIRED":
        return AppError(ErrorCode.MODEL_CALL_OUTCOME_UNKNOWN)
    if reason == "EVIDENCE_INVALID":
        return AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    return AppError(ErrorCode.COMMON_INTERNAL_ERROR)


def _task_actor(owner: ModelCallOwner, actor: uuid.UUID | None) -> uuid.UUID | None:
    if isinstance(owner, TaskCallOwner):
        if actor is None:
            raise AppError(ErrorCode.TASK_ACCESS_DENIED)
        return actor
    return None


def _verify_request_target(
    request: ModelCapacityReservationRequest, candidate: Candidate
) -> None:
    if (
        candidate.deployment_id != request.deployment_id
        or candidate.credential_id != request.credential_id
    ):
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    if (
        candidate.credential_revision != request.credential_revision
        or candidate.key_resource_id != request.key_resource_id
        or candidate.quota_group_id != request.quota_group_id
    ):
        raise AppError(ErrorCode.MODEL_CREDENTIAL_CHANGED)


def _require_grant_identity(
    *,
    routing: ReservationRouting,
    request: ModelCapacityReservationRequest,
    actor_user_id: uuid.UUID | None,
    configured: tuple[Candidate, ...],
) -> None:
    if (
        routing.call_attempt_id != request.call_attempt_id
        or routing.model_id != request.model_id
        or routing.owner_type != request.owner.kind
        or routing.owner_id != _owner_ref(request.owner)
        or routing.workload != request.workload
        or routing.task_actor_user_id != actor_user_id
    ):
        raise AppError(ErrorCode.MODEL_CALL_LEASE_LOST)
    if not any(
        item.enabled and item.deployment_id == routing.deployment_id
        and item.credential_id == routing.credential_id
        and item.credential_revision == routing.credential_revision
        and item.key_resource_id == routing.key_resource_id
        and item.quota_group_id == routing.quota_group_id for item in configured
    ):
        raise AppError(ErrorCode.MODEL_CALL_LEASE_LOST)


async def _authorize_task(
    session: AsyncSession,
    *,
    tenant_id: str,
    task_execution_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
) -> None:
    row = (
        await session.execute(
            sa.text(
                "SELECT actor_user_id, status FROM task.task_execution"
                " WHERE id = :id AND tenant_id = :tenant_id AND is_deleted = false FOR SHARE"
            ),
            {"id": task_execution_id, "tenant_id": tenant_id},
        )
    ).mappings().one_or_none()
    if row is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    if actor_user_id is None or row["actor_user_id"] != actor_user_id:
        raise AppError(ErrorCode.TASK_ACCESS_DENIED)
    if row["status"] in TERMINAL_TASK_STATUSES:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)


def _evidence_record(
    *,
    tenant_id: str,
    request: ModelCapacityReservationRequest,
    routing: ReservationRouting,
    lease_owner: str,
    epoch: int,
    reserved_tokens: int,
    issued_ms: int,
    lease_until_ms: int,
    deadline_ms: int,
) -> EvidenceRecord:
    return EvidenceRecord(
        tenant_id=tenant_id,
        call_attempt_id=request.call_attempt_id,
        reservation_id=routing.reservation_id,
        owner_type=routing.owner_type,
        owner_id=routing.owner_id,
        task_actor_user_id=routing.task_actor_user_id,
        model_id=routing.model_id,
        deployment_id=routing.deployment_id,
        credential_id=routing.credential_id,
        credential_revision=routing.credential_revision,
        key_resource_id=routing.key_resource_id,
        quota_group_id=routing.quota_group_id,
        workload=routing.workload,
        lease_owner=lease_owner,
        epoch=epoch,
        reserved_tokens=reserved_tokens,
        issued_at=_dt(issued_ms),
        lease_until=_dt(lease_until_ms),
        deadline_at=_dt(deadline_ms),
    )


class ModelControlService:
    """模型调用实时控制面：reserve/renew/settle 与旧控制表完全解耦。"""

    def __init__(
        self,
        session_factory_provider: SessionFactoryProvider,
        *,
        redis_store: ModelControlRedisStore | None = None,
        lease_duration_sec: int | None = None,
        retention: ModelControlRetention | None = None,
        unknown_limit: int | None = None,
        max_retained_attempts: int | None = None,
        gate: PoolLockGate | None = None,
    ) -> None:
        settings = process_settings()
        self._sessions = session_factory_provider
        self._redis_store = redis_store
        self._lease_seconds = (
            lease_duration_sec
            if lease_duration_sec is not None
            else settings.model_call_lease_sec
        )
        self._retention = retention or ModelControlRetention(
            tombstone_min_retention_ms=settings.model_control_tombstone_min_retention_ms,
            settlement_grace_ms=settings.model_control_settlement_grace_ms,
        )
        self._unknown_limit = (
            unknown_limit
            if unknown_limit is not None
            else settings.model_control_max_unknown
        )
        self._max_retained_attempts = (
            max_retained_attempts
            if max_retained_attempts is not None
            else settings.model_control_max_retained_attempts
        )
        self._gate = gate or process_pool_lock_gate()

    @property
    def gate(self) -> PoolLockGate:
        return self._gate

    def _store(self) -> ModelControlRedisStore:
        if self._redis_store is not None:
            return self._redis_store
        return default_model_control_store()

    async def verify_attempts(
        self, *, tenant_id: str, owner: TaskCallOwner | RunCallOwner, attempts: tuple[ModelAttemptRef, ...],
        actor_user_id: uuid.UUID | None = None, read_session: AsyncSession | None = None,
    ) -> dict[uuid.UUID, ModelAttemptFact]:
        """Exceptional recovery only. No routing lookup, capacity mutation or per-attempt query."""
        async with (nullcontext(read_session) if read_session is not None else self._sessions()()) as session:
            if isinstance(owner, TaskCallOwner):
                if actor_user_id is None:
                    raise AppError(ErrorCode.TASK_ACCESS_DENIED)
                await require_task_execution(
                    session, tenant_id=tenant_id, task_execution_id=owner.task_execution_id,
                    actor_user_id=actor_user_id,
                )
            records = await ModelCallEvidenceStore(retention=self._retention).get_batch(
                session, tenant_id=tenant_id, call_attempt_ids=[ref.call_attempt_id for ref in attempts],
            )
        facts: dict[uuid.UUID, ModelAttemptFact] = {}
        for ref in attempts:
            record = records.get(ref.call_attempt_id)
            if (
                record is None or record.owner_type != owner.kind or record.owner_id != _owner_id(owner)
                or record.task_actor_user_id != actor_user_id or record.model_id != ref.model_id
                or record.deadline_at != _dt(_ms(ref.deadline_at))
                or (isinstance(owner, TaskCallOwner) and record.workload != "BACKGROUND")
            ):
                facts[ref.call_attempt_id] = ModelAttemptFact(state="UNVERIFIED")
            else:
                facts[ref.call_attempt_id] = ModelAttemptFact.model_validate({
                    "state": record.state, "outcome": record.outcome,
                })
        return facts

    async def reserve(
        self,
        *,
        tenant_id: str,
        lease_owner: str,
        request: ModelCapacityReservationRequest,
        candidates: list[MemberRef] | tuple[MemberRef, ...] | None = None,
        policy: ModelDispatchPolicy | None = None,
        task_actor_user_id: uuid.UUID | None = None,
        wait_since: datetime | None = None,
    ) -> CapacityReservation:
        """reserve：配置 FOR SHARE → Redis RESERVE → 同事务 evidence 提交。"""
        selected_policy = policy or _default_policy()
        actor = _task_actor(request.owner, task_actor_user_id)
        explicit = candidates is None

        async def resolver(
            session: AsyncSession,
        ) -> tuple[ModelCapacityReservationRequest, tuple[Candidate, ...]]:
            reader = ModelConfigReader(session)
            if isinstance(request.owner, TaskCallOwner):
                await _authorize_task(
                    session,
                    tenant_id=tenant_id,
                    task_execution_id=request.owner.task_execution_id,
                    actor_user_id=actor,
                )
                if request.workload != "BACKGROUND":
                    raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
            if explicit:
                try:
                    candidate = await reader.read_task_candidate(
                        tenant_id=tenant_id,
                        model_id=request.model_id,
                        deployment_id=request.deployment_id,
                        credential_id=request.credential_id,
                    )
                except ModelConfigMissing as exc:
                    raise AppError(ErrorCode.COMMON_NOT_FOUND) from exc
                _verify_request_target(request, candidate)
                return request, (candidate,)
            assert candidates is not None
            refs = [
                item
                if isinstance(item, MemberRef)
                else MemberRef(
                    deployment_id=item.deployment_id,
                    credential_id=item.credential_id,
                    weight=item.weight,
                )
                for item in candidates
            ]
            configured = await reader.read_candidates_for_reserve(
                tenant_id=tenant_id, model_id=request.model_id, members=refs
            )
            if not configured or not any(candidate.enabled for candidate in configured):
                raise AppError(ErrorCode.CREDENTIAL_MISSING)
            return request, configured

        return await self._reserve_flow(
            tenant_id=tenant_id,
            lease_owner=lease_owner,
            resolver=resolver,
            policy=selected_policy,
            actor_user_id=actor,
            request_owner_hint=request,
            wait_since=wait_since,
        )

    async def reserve_task(
        self, *, tenant_id: str, actor_user_id: uuid.UUID, request: TaskCapacityReservationRequest,
    ) -> CapacityReservation:
        execution_id = request.owner.task_execution_id

        async def resolver(
            session: AsyncSession,
        ) -> tuple[ModelCapacityReservationRequest, tuple[Candidate, ...]]:
            await _authorize_task(
                session, tenant_id=tenant_id, task_execution_id=execution_id, actor_user_id=actor_user_id,
            )
            members = [MemberRef(m.deployment_id, m.credential_id, m.weight) for m in request.members]
            configured = await ModelConfigReader(session).read_candidates_for_reserve(
                tenant_id=tenant_id, model_id=request.model_id, members=members,
            )
            if len(configured) != len(members):
                raise AppError(ErrorCode.COMMON_NOT_FOUND)
            versions = {m.deployment_id: m.revision for m in request.members}
            if any(c.credential_revision != versions[c.deployment_id] for c in configured):
                raise AppError(ErrorCode.MODEL_CREDENTIAL_CHANGED)
            if not any(c.enabled for c in configured):
                raise AppError(ErrorCode.CREDENTIAL_MISSING)
            first = configured[0]
            return ModelCapacityReservationRequest(
                call_attempt_id=request.call_attempt_id,
                model_id=request.model_id,
                deployment_id=first.deployment_id,
                credential_id=first.credential_id,
                credential_revision=first.credential_revision,
                key_resource_id=first.key_resource_id,
                quota_group_id=first.quota_group_id,
                owner=TaskCallOwner(task_execution_id=execution_id),
                workload="BACKGROUND",
                deadline_at=request.deadline_at,
                reserved_tokens=request.reserved_tokens,
            ), configured

        return await self._reserve_flow(
            tenant_id=tenant_id, lease_owner=f"{TASK_LEASE_OWNER_PREFIX}{execution_id}",
            resolver=resolver, policy=_default_policy(), actor_user_id=actor_user_id,
            request_owner_hint=None, wait_since=None,
        )

    async def reserve_probe(
        self,
        *,
        tenant_id: str,
        probe_id: uuid.UUID,
        model_id: uuid.UUID,
        credential_id: uuid.UUID,
        call_attempt_id: uuid.UUID,
        deadline_at: datetime,
        reserved_tokens: int,
        lease_owner: str = PROBE_LEASE_OWNER,
    ) -> CapacityReservation:
        """API-17 探针：同一短 PG 事务内解析当前成员配置并预占。"""

        async def resolver(
            session: AsyncSession,
        ) -> tuple[ModelCapacityReservationRequest, tuple[Candidate, ...]]:
            reader = ModelConfigReader(session)
            try:
                candidate = await reader.read_probe_candidate(
                    tenant_id=tenant_id, model_id=model_id, credential_id=credential_id
                )
            except ModelConfigMissing as exc:
                raise AppError(ErrorCode.COMMON_NOT_FOUND) from exc
            request = ModelCapacityReservationRequest(
                call_attempt_id=call_attempt_id,
                model_id=model_id,
                deployment_id=candidate.deployment_id,
                credential_id=candidate.credential_id,
                credential_revision=candidate.credential_revision,
                key_resource_id=candidate.key_resource_id,
                quota_group_id=candidate.quota_group_id,
                owner=ProbeCallOwner(probe_id=probe_id),
                workload="PROBE",
                deadline_at=deadline_at,
                reserved_tokens=reserved_tokens,
            )
            return request, (candidate,)

        return await self._reserve_flow(
            tenant_id=tenant_id,
            lease_owner=lease_owner,
            resolver=resolver,
            policy=_default_policy(),
            actor_user_id=None,
            request_owner_hint=None,
            wait_since=None,
        )

    async def _reserve_flow(
        self,
        *,
        tenant_id: str,
        lease_owner: str,
        resolver: SessionResolver,
        policy: ModelDispatchPolicy,
        actor_user_id: uuid.UUID | None,
        request_owner_hint: ModelCapacityReservationRequest | None,
        wait_since: datetime | None,
    ) -> CapacityReservation:
        started = time.monotonic()
        attempt = _ReserveAttempt()
        try:
            await self._run_reserve(
                attempt,
                tenant_id=tenant_id,
                lease_owner=lease_owner,
                resolver=resolver,
                policy=policy,
                actor_user_id=actor_user_id,
                wait_since=wait_since,
            )
            grant = attempt.grant
            if grant is None or attempt.request is None:
                raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
            self._require_fresh_grant(grant)
            return self._reservation_result(grant, attempt.request, started)
        except EvidenceRejected as exc:
            await self._release_before_commit(tenant_id, attempt)
            error = _map_evidence_error(exc)
            self._record_reserve_error(error.code, attempt.grant, request_owner_hint)
            raise error from exc
        except AppError as exc:
            await self._release_before_commit(tenant_id, attempt)
            self._record_reserve_error(exc.code, attempt.grant, request_owner_hint)
            raise
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            await self._release_before_commit(tenant_id, attempt)
            error = _map_control_error(exc)
            self._record_reserve_error(error.code, attempt.grant, request_owner_hint)
            raise error from exc
        except (asyncio.CancelledError, Exception):
            await self._release_before_commit(tenant_id, attempt)
            raise

    async def _run_reserve(
        self,
        attempt: _ReserveAttempt,
        *,
        tenant_id: str,
        lease_owner: str,
        resolver: SessionResolver,
        policy: ModelDispatchPolicy,
        actor_user_id: uuid.UUID | None,
        wait_since: datetime | None,
    ) -> None:
        async with self._gate.hold():
            async with self._sessions()() as session:
                await self._reserve_transaction(
                    session,
                    attempt,
                    tenant_id=tenant_id,
                    lease_owner=lease_owner,
                    resolver=resolver,
                    policy=policy,
                    actor_user_id=actor_user_id,
                    wait_since=wait_since,
                )

    async def _reserve_transaction(
        self,
        session: AsyncSession,
        attempt: _ReserveAttempt,
        *,
        tenant_id: str,
        lease_owner: str,
        resolver: SessionResolver,
        policy: ModelDispatchPolicy,
        actor_user_id: uuid.UUID | None,
        wait_since: datetime | None,
    ) -> None:
        try:
            async with session.begin():
                await self._prepare_reserve_body(
                    session,
                    attempt,
                    tenant_id=tenant_id,
                    lease_owner=lease_owner,
                    resolver=resolver,
                    policy=policy,
                    actor_user_id=actor_user_id,
                    wait_since=wait_since,
                )
                # 从 COMMIT 开始，取消或丢失回执都不能再按回滚直接归还 Redis 容量。
                attempt.commit_started = True
        except Exception as exc:
            if not attempt.commit_started or attempt.record is None:
                raise
            await self._handle_reserve_commit_error(attempt.record, exc)

    async def _prepare_reserve_body(
        self,
        session: AsyncSession,
        attempt: _ReserveAttempt,
        *,
        tenant_id: str,
        lease_owner: str,
        resolver: SessionResolver,
        policy: ModelDispatchPolicy,
        actor_user_id: uuid.UUID | None,
        wait_since: datetime | None,
    ) -> None:
        request, configured = await resolver(session)
        attempt.request = request
        grant = await self._redis_reserve(
            tenant_id=tenant_id,
            lease_owner=lease_owner,
            request=request,
            configured=configured,
            policy=policy,
            actor_user_id=actor_user_id,
            wait_since=wait_since,
        )
        attempt.grant = grant
        _require_grant_identity(
            routing=grant.routing,
            request=request,
            actor_user_id=actor_user_id,
            configured=configured,
        )
        record = _evidence_record(
            tenant_id=tenant_id,
            request=request,
            routing=grant.routing,
            lease_owner=lease_owner,
            epoch=grant.epoch,
            reserved_tokens=grant.reserved_tokens,
            issued_ms=grant.issued_ms,
            lease_until_ms=grant.lease_until_ms,
            deadline_ms=grant.deadline_ms,
        )
        attempt.record = record
        evidence = ModelCallEvidenceStore(retention=self._retention)
        if grant.reused:
            await evidence.replay_existing(session, record)
        else:
            await evidence.insert(session, record)

    async def _handle_reserve_commit_error(
        self,
        record: EvidenceRecord,
        exc: Exception,
    ) -> None:
        status, evidence_error = await self._classify_reserve_commit(record)
        if status == "committed":
            return
        if status == "conflict" and evidence_error is not None:
            raise evidence_error from exc
        logger.warning(
            "model_reserve_commit_unconfirmed_retained",
            extra={"attempt_id": str(record.call_attempt_id), "status": status},
        )
        raise exc

    def _require_fresh_grant(self, grant: ReserveGrant) -> None:
        now_ms = _ms(datetime.now(UTC))
        if grant.deadline_ms > now_ms and grant.lease_until_ms > now_ms:
            return
        logger.warning(
            "model_reserve_grant_expired_after_commit",
            extra={"attempt_id": str(grant.routing.call_attempt_id)},
        )
        code = (
            ErrorCode.MODEL_WAIT_TIMEOUT
            if grant.deadline_ms <= now_ms
            else ErrorCode.MODEL_CALL_LEASE_LOST
        )
        raise AppError(code)

    def _reservation_result(
        self,
        grant: ReserveGrant,
        request: ModelCapacityReservationRequest,
        started: float,
    ) -> CapacityReservation:
        reservation = CapacityReservation(
            reservation_id=grant.routing.reservation_id,
            call_attempt_id=grant.routing.call_attempt_id,
            epoch=grant.epoch,
            lease_owner=grant.lease_owner,
            state=grant.state,
            issued_at=_dt(grant.issued_ms),
            lease_until=_dt(grant.lease_until_ms),
            reserved_tokens=grant.reserved_tokens,
            reused=grant.reused,
            routing=grant.routing,
            dispatch_epoch=grant.dispatch_epoch,
            dispatch_count=grant.dispatch_count,
        )
        record_outcome(
            MODEL_CAPACITY_METRIC,
            "REUSED" if grant.reused else "RESERVED",
            {"workload": request.workload},
        )
        record_latency(
            MODEL_CALL_SECONDS,
            time.monotonic() - started,
            {"stage": "reserve_total"},
        )
        return reservation

    def _record_reserve_error(
        self,
        code: str,
        grant: ReserveGrant | None,
        request_owner_hint: ModelCapacityReservationRequest | None,
    ) -> None:
        record_outcome(
            MODEL_CAPACITY_METRIC,
            code,
            {"workload": _workload_of(request_owner_hint, grant)},
        )

    async def _release_before_commit(
        self, tenant_id: str, attempt: _ReserveAttempt
    ) -> None:
        if attempt.grant is not None and not attempt.grant.reused and not attempt.commit_started:
            await self._release_grant_quietly(tenant_id, attempt.grant)

    async def _redis_reserve(
        self,
        *,
        tenant_id: str,
        lease_owner: str,
        request: ModelCapacityReservationRequest,
        configured: tuple[Candidate, ...],
        policy: ModelDispatchPolicy,
        actor_user_id: uuid.UUID | None,
        wait_since: datetime | None,
    ) -> ReserveGrant:
        # 同一 attempt 的 reservation 映射键稳定：重放时 Lua 仍用显式 KEYS 命中既有映射。
        reservation_id = reservation_id_for(tenant_id, request.call_attempt_id)
        spec = ReserveSpec(
            call_attempt_id=request.call_attempt_id,
            reservation_id=reservation_id,
            owner_type=request.owner.kind,
            owner_id=_owner_ref(request.owner),
            task_actor_user_id=actor_user_id,
            workload=request.workload,
            model_id=request.model_id,
            policy_hash=policy.policy_hash,
            lease_owner=lease_owner,
            reserved_tokens=request.reserved_tokens,
            deadline_at=request.deadline_at,
            lease_ttl_ms=self._lease_seconds * 1000,
            candidates=configured,
            dispatch_epoch_sec=policy.dispatch_epoch_sec,
            window_ms=QUOTA_WINDOW_SECONDS * 1000,
            unknown_limit=self._unknown_limit,
            max_retained_attempts=self._max_retained_attempts,
            interactive_weight=policy.interactive_weight,
            background_weight=policy.background_weight,
            aging_interval_sec=policy.aging_interval_sec,
            wait_since_ms=None if wait_since is None else _ms(wait_since),
        )

        async def release(grant: ReserveGrant) -> None:
            if not grant.reused:
                await self._release_grant_quietly(tenant_id, grant)

        return await reserve_or_release(self._store().reserve(tenant_id, spec), release)

    async def _classify_reserve_commit(
        self, record: EvidenceRecord
    ) -> tuple[Literal["committed", "absent", "unverifiable", "conflict"], EvidenceRejected | None]:
        """COMMIT 异常后的新短事务核实：仅确认已提交时恢复成功；其余保守保留预占。"""
        try:
            async with self._sessions()() as check_session:
                await ModelCallEvidenceStore(retention=self._retention).replay_existing(
                    check_session, record
                )
        except EvidenceRejected as exc:
            if exc.reason == REASON_REPLAY_PENDING:
                return "absent", None
            return "conflict", exc
        except Exception as verify_exc:  # noqa: BLE001 —— 核验本身就是异常路径的最后防线
            logger.warning(
                "model_reserve_commit_verify_failed",
                extra={
                    "attempt_id": str(record.call_attempt_id),
                    "error_type": type(verify_exc).__name__,
                },
            )
            return "unverifiable", None
        return "committed", None

    async def _release_grant_quietly(self, tenant_id: str, grant: ReserveGrant) -> None:
        try:
            await self._store().settle(
                tenant_id,
                call_attempt_id=grant.routing.call_attempt_id,
                epoch=grant.epoch,
                lease_owner=grant.lease_owner,
                outcome="NOT_SENT",
                trusted_evidence=True,
                routing=grant.routing,
            )
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            logger.warning(
                "model_control_release_unsent_failed",
                extra={"code": getattr(exc, "code", type(exc).__name__)},
            )

    async def routing_for_reservation(
        self, tenant_id: str, reservation_id: uuid.UUID
    ) -> ReservationRouting | None:
        """API-17/29 一次 GET 定位 routing；缺失返回 None（由端口映射 404）。"""
        try:
            return await self._store().get_routing(tenant_id, reservation_id)
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            raise _map_control_error(exc) from exc

    async def renew(
        self,
        *,
        tenant_id: str,
        call_attempt_id: uuid.UUID,
        epoch: int,
        lease_owner: str,
        deadline_at: datetime | None = None,  # noqa: ARG002 - frozen deadline lives in Redis
        routing: ReservationRouting | None = None,
        reservation_id: uuid.UUID | None = None,
    ) -> CapacityRenewal:
        """只核 Redis（零 PG IO）；routing 未知时按 lease/reservation 读取一次（≤2 RTT）。"""
        try:
            store = self._store()
            resolved = await self._resolve_routing(
                store,
                tenant_id=tenant_id,
                call_attempt_id=call_attempt_id,
                routing=routing,
                reservation_id=reservation_id,
            )
            grant = await store.renew(
                tenant_id,
                call_attempt_id=call_attempt_id,
                epoch=epoch,
                lease_owner=lease_owner,
                lease_ttl_ms=self._lease_seconds * 1000,
                requested_deadline_ms=None if deadline_at is None else _ms(deadline_at),
                routing=resolved,
            )
            return CapacityRenewal(
                reservation_id=grant.reservation_id,
                call_attempt_id=grant.call_attempt_id,
                epoch=grant.epoch,
                lease_owner=grant.lease_owner,
                lease_until=_dt(grant.lease_until_ms),
                state=grant.state,
            )
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            error = _map_control_error(exc)
            if error.code == ErrorCode.MODEL_CALL_LEASE_LOST:
                record_outcome(MODEL_LEASE_LOST_METRIC, "renew")
            record_outcome(MODEL_SETTLEMENT_METRIC, error.code)
            raise error from exc

    async def settle(
        self,
        *,
        tenant_id: str,
        call_attempt_id: uuid.UUID,
        settlement: ModelCallSettlement,
        routing: ReservationRouting | None = None,
        reservation_id: uuid.UUID | None = None,
        trusted_not_sent: bool = True,
        internal_reconcile: bool = False,
        audit: AuditCallback | None = None,
    ) -> CapacityRelease:
        """PG 前置校验/终态提交后才 Redis SETTLE；UNKNOWN 走 PG-first 标记。"""
        store = self._store()
        try:
            resolved = await self._resolve_routing(
                store,
                tenant_id=tenant_id,
                call_attempt_id=call_attempt_id,
                routing=routing,
                reservation_id=reservation_id,
            )
            if not _releases_capacity(settlement):
                return await self._settle_unknown_flow(
                    store=store,
                    tenant_id=tenant_id,
                    call_attempt_id=call_attempt_id,
                    epoch=settlement.epoch,
                    lease_owner=settlement.lease_owner,
                    routing=resolved,
                    audit=audit,
                )
            return await self._settle_terminal_flow(
                store=store,
                tenant_id=tenant_id,
                call_attempt_id=call_attempt_id,
                settlement=settlement,
                routing=resolved,
                trusted_not_sent=trusted_not_sent,
                internal_reconcile=internal_reconcile,
                audit=audit,
            )
        except EvidenceRejected as exc:
            error = _map_evidence_error(exc)
            record_outcome(MODEL_SETTLEMENT_METRIC, error.code)
            raise error from exc
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            error = _map_control_error(exc)
            record_outcome(MODEL_SETTLEMENT_METRIC, error.code)
            raise error from exc

    async def _settle_terminal_flow(
        self,
        *,
        store: ModelControlRedisStore,
        tenant_id: str,
        call_attempt_id: uuid.UUID,
        settlement: ModelCallSettlement,
        routing: ReservationRouting,
        trusted_not_sent: bool,
        internal_reconcile: bool,
        audit: AuditCallback | None,
    ) -> CapacityRelease:
        outcome = str(settlement.outcome)
        request = EvidenceFinalization(
            tenant_id=tenant_id,
            call_attempt_id=call_attempt_id,
            owner_type=routing.owner_type,
            owner_id=routing.owner_id,
            lease_owner=settlement.lease_owner,
            epoch=settlement.epoch,
            outcome=outcome,
            task_actor_user_id=routing.task_actor_user_id,
            usage=settlement.usage,
            completion_proof=settlement.remote_completion,
            trusted_not_sent=bool(trusted_not_sent and outcome == "NOT_SENT"),
            internal_reconcile=internal_reconcile,
        )
        writer = CompletionEvidenceWriter(
            ModelCallEvidenceStore(retention=self._retention), self._sessions
        )
        result = await writer.finalize(request, audit=audit)
        return await self._publish_settlement(store, routing, request, result)

    @staticmethod
    async def _publish_settlement(
        store: ModelControlRedisStore,
        routing: ReservationRouting,
        request: EvidenceFinalization,
        result: CompletionWriteResult,
    ) -> CapacityRelease:
        try:
            settled = await store.settle(
                request.tenant_id,
                call_attempt_id=request.call_attempt_id,
                epoch=request.epoch,
                lease_owner=request.lease_owner,
                outcome=result.outcome,
                usage=result.usage,
                trusted_evidence=result.outcome in {"NOT_SENT", "ADMIN_SETTLED"},
                retention_until_ms=_ms(result.retention_until),
                routing=routing,
            )
        except ModelControlUnavailable as exc:
            if not (result.committed and result.outcome == request.outcome == "SUCCEEDED"):
                raise
            error = _map_control_error(exc)
            record_outcome(MODEL_SETTLEMENT_METRIC, error.code)
            raise SuccessReplayPending(error.code, data=error.data) from exc
        record_outcome(MODEL_SETTLEMENT_METRIC, settled.state)
        return CapacityRelease(
            reservation_id=routing.reservation_id,
            call_attempt_id=request.call_attempt_id,
            epoch=request.epoch,
            state=settled.state,
            released=settled.released,
        )

    async def _settle_unknown_flow(
        self,
        *,
        store: ModelControlRedisStore,
        tenant_id: str,
        call_attempt_id: uuid.UUID,
        epoch: int,
        lease_owner: str,
        routing: ReservationRouting,
        audit: AuditCallback | None = None,
    ) -> CapacityRelease:
        evidence = ModelCallEvidenceStore(retention=self._retention)
        async with self._sessions()() as session:
            async with session.begin():
                row = await evidence.mark_unknown_checked(
                    session,
                    tenant_id=tenant_id,
                    call_attempt_id=call_attempt_id,
                    owner_type=routing.owner_type,
                    owner_id=routing.owner_id,
                    task_actor_user_id=routing.task_actor_user_id,
                    lease_owner=lease_owner,
                    epoch=epoch,
                )
                if audit is not None:
                    await audit(session)
        if row.state == "SETTLED":
            usage = _usage_from_row(row)
            settled = await store.settle(
                tenant_id,
                call_attempt_id=call_attempt_id,
                epoch=epoch,
                lease_owner=lease_owner,
                outcome=str(row.outcome),
                usage=usage,
                trusted_evidence=True,
                retention_until_ms=_ms(row.retention_until) if row.retention_until else None,
                routing=routing,
            )
        else:
            settled = await store.settle(
                tenant_id,
                call_attempt_id=call_attempt_id,
                epoch=epoch,
                lease_owner=lease_owner,
                outcome="UNKNOWN",
                routing=routing,
            )
        record_outcome(MODEL_SETTLEMENT_METRIC, settled.state)
        return CapacityRelease(
            reservation_id=routing.reservation_id,
            call_attempt_id=call_attempt_id,
            epoch=epoch,
            state=settled.state,
            released=settled.released,
        )

    async def mark_unknown(
        self,
        *,
        tenant_id: str,
        call_attempt_id: uuid.UUID,
        epoch: int,
        lease_owner: str,
        routing: ReservationRouting | None = None,
        audit: AuditCallback | None = None,
    ) -> CapacityRelease:
        store = self._store()
        resolved = await self._resolve_routing(
            store,
            tenant_id=tenant_id,
            call_attempt_id=call_attempt_id,
            routing=routing,
            reservation_id=None,
        )
        try:
            return await self._settle_unknown_flow(
                store=store,
                tenant_id=tenant_id,
                call_attempt_id=call_attempt_id,
                epoch=epoch,
                lease_owner=lease_owner,
                routing=resolved,
                audit=audit,
            )
        except EvidenceRejected as exc:
            raise _map_evidence_error(exc) from exc
        except (ModelControlRejected, ModelControlUnavailable) as exc:
            raise _map_control_error(exc) from exc

    async def release_unsent(
        self,
        *,
        tenant_id: str,
        call_attempt_id: uuid.UUID,
        epoch: int,
        lease_owner: str,
        routing: ReservationRouting | None = None,
        audit: AuditCallback | None = None,
    ) -> CapacityRelease:
        settlement = ModelCallSettlement(
            epoch=epoch, lease_owner=lease_owner, outcome="NOT_SENT"
        )
        return await self.settle(
            tenant_id=tenant_id,
            call_attempt_id=call_attempt_id,
            settlement=settlement,
            routing=routing,
            audit=audit,
        )

    async def sweep_expired(
        self, *, tenant_id: str, limit: int = EXPIRED_SWEEP_LIMIT
    ) -> Any:
        """Leader SWEEP (TASK-008): reconcile terminal evidence and mark expired UNKNOWN."""
        from .model_control_sweep import ModelControlSweep

        sweep = ModelControlSweep(
            self._sessions, redis_store=self._redis_store, limit=limit
        )
        return await sweep.sweep_tenant(tenant_id, limit=limit)

    async def _resolve_routing(
        self,
        store: ModelControlRedisStore,
        *,
        tenant_id: str,
        call_attempt_id: uuid.UUID,
        routing: ReservationRouting | None,
        reservation_id: uuid.UUID | None,
    ) -> ReservationRouting:
        if routing is not None:
            if routing.call_attempt_id != call_attempt_id:
                raise AppError(ErrorCode.MODEL_CALL_LEASE_LOST)
            return routing
        if reservation_id is not None:
            resolved = await store.get_routing(tenant_id, reservation_id)
            if resolved is None:
                raise AppError(ErrorCode.COMMON_NOT_FOUND)
            if resolved.call_attempt_id != call_attempt_id:
                raise AppError(ErrorCode.MODEL_CALL_LEASE_LOST)
            return resolved
        resolved = await store.get_lease_routing(tenant_id, call_attempt_id)
        if resolved is None:
            resolved = await self._routing_from_evidence(tenant_id, call_attempt_id)
        return resolved

    async def _routing_from_evidence(
        self, tenant_id: str, call_attempt_id: uuid.UUID
    ) -> ReservationRouting:
        async with self._sessions()() as session:
            row = await session.scalar(
                sa.select(ModelCallEvidence).where(
                    ModelCallEvidence.tenant_id == tenant_id,
                    ModelCallEvidence.id == call_attempt_id,
                    ModelCallEvidence.is_deleted.is_(False),
                )
            )
        if row is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return ReservationRouting(
            call_attempt_id=row.id,
            reservation_id=row.reservation_id,
            owner_type=cast(Literal["RUN", "MEMORY_JOB", "PROBE", "TASK"], row.owner_type),
            owner_id=row.owner_id,
            workload=cast(Literal["INTERACTIVE", "BACKGROUND", "PROBE"], row.workload),
            model_id=row.model_id,
            policy_hash="0" * 64,
            deployment_id=row.deployment_id,
            credential_id=row.credential_id,
            credential_revision=row.credential_revision,
            key_resource_id=row.key_resource_id,
            quota_group_id=row.quota_group_id,
            task_actor_user_id=row.task_actor_user_id,
            task_execution_id=row.owner_id if row.owner_type == "TASK" else None,
        )


def _workload_of(
    request: ModelCapacityReservationRequest | None, grant: ReserveGrant | None
) -> str:
    if request is not None:
        return request.workload
    if grant is not None:
        return str(grant.routing.workload)
    return "UNKNOWN"


def _releases_capacity(settlement: ModelCallSettlement) -> bool:
    if settlement.outcome == "UNKNOWN":
        return False
    return bool(settlement.can_release_capacity)


def _usage_from_row(row: EvidenceRecord) -> ModelTokenUsage | None:
    if row.input_tokens is None:
        return None
    return ModelTokenUsage(
        input_tokens=row.input_tokens, output_tokens=row.output_tokens or 0
    )


ModelCapacityService = ModelControlService


__all__ = [
    "CapacityRelease",
    "CapacityRenewal",
    "CapacityReservation",
    "EXPIRED_SWEEP_LIMIT",
    "EXPIRED_SWEEP_LIMIT_MAX",
    "INITIAL_LEASE_EPOCH",
    "ModelCapacityService",
    "ModelControlService",
    "PROBE_LEASE_OWNER",
    "PoolLockGate",
    "QUOTA_WINDOW_SECONDS",
    "SuccessReplayPending",
    "TASK_LEASE_OWNER_PREFIX",
    "default_model_control_store",
    "process_pool_lock_gate",
]
