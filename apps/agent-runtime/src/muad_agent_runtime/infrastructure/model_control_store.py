"""Redis model-control store: explicit KEYS, EVALSHA/EVAL, status mapping (TASK-006).

所有 Redis key 由 `muad_contracts.model_control` 显式构造并在客户端校验同租户/同 slot；
Lua 脚本只通过显式 KEYS 访问。Redis 不可用/错误显式映射为 `ModelControlUnavailable`；
Lua 封闭错误名映射为 `ModelControlRejected`，不把 Redis 原始异常直接暴露给业务。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, cast
from uuid import UUID

from muad_contracts.model_control import (
    ReservationRouting,
    active_expiry_key,
    cap_group_key,
    cap_key_resource_key,
    dispatch_key,
    is_retryable_control_error,
    leader_key,
    lease_key,
    live_cred_key,
    live_group_key,
    map_control_error,
    meta_key,
    reservation_key,
    settled_index_key,
    unknown_index_key,
    validate_script_keys,
    workload_key,
)
from muad_contracts.model_pool import ModelTokenUsage
from redis.exceptions import RedisClusterException, RedisError

from .model_control_lua import SCRIPTS

MAX_BATCH_CLEANUP = 128


class _AsyncRedis(Protocol):
    async def execute_command(self, *args: Any, **options: Any) -> Any: ...

    async def get(self, name: str) -> Any: ...

    async def hgetall(self, name: str) -> Any: ...


class ModelControlUnavailable(RuntimeError):
    """Redis 不可达/命令错误（显式 fail-closed，不降级到 PG）。"""


class ModelControlRejected(RuntimeError):
    def __init__(self, code: str, *, reason: str | None = None) -> None:
        self.code = code.strip().upper()
        self.reason = reason
        self.retryable = is_retryable_control_error(self.code)
        try:
            self.business_code = map_control_error(self.code)
        except ValueError:
            self.business_code = self.code
        super().__init__(self.code)


@dataclass(frozen=True, slots=True)
class Candidate:
    deployment_id: UUID
    credential_id: UUID
    credential_revision: int
    key_resource_id: UUID
    quota_group_id: UUID | None
    weight: int
    enabled: bool
    key_max_inflight: int
    key_rpm: int | None = None
    key_tpm: int | None = None
    group_max_inflight: int | None = None
    group_rpm: int | None = None
    group_tpm: int | None = None


@dataclass(frozen=True, slots=True)
class ReserveSpec:
    call_attempt_id: UUID
    reservation_id: UUID
    owner_type: Literal["RUN", "MEMORY_JOB", "PROBE", "TASK"]
    owner_id: UUID
    task_actor_user_id: UUID | None
    workload: Literal["INTERACTIVE", "BACKGROUND", "PROBE"]
    model_id: UUID
    policy_hash: str
    lease_owner: str
    reserved_tokens: int
    deadline_at: datetime
    lease_ttl_ms: int
    candidates: tuple[Candidate, ...]
    dispatch_epoch_sec: int = 60
    window_ms: int = 60_000
    unknown_limit: int | None = None
    interactive_weight: int = 8
    background_weight: int = 1
    aging_interval_sec: int = 30
    wait_since_ms: int | None = None


@dataclass(frozen=True, slots=True)
class ReserveGrant:
    tenant_id: str
    routing: ReservationRouting
    lease_owner: str
    state: str
    issued_ms: int
    lease_until_ms: int
    deadline_ms: int
    reserved_tokens: int
    epoch: int
    reused: bool
    dispatch_epoch: int | None = None
    dispatch_count: int | None = None


@dataclass(frozen=True, slots=True)
class RenewGrant:
    tenant_id: str
    call_attempt_id: UUID
    reservation_id: UUID
    epoch: int
    lease_owner: str
    lease_until_ms: int
    deadline_ms: int
    state: str


@dataclass(frozen=True, slots=True)
class SettleResult:
    tenant_id: str
    call_attempt_id: UUID
    state: str
    released: bool
    outcome: str | None = None
    retained_until_ms: int | None = None
    idempotent: bool = False


@dataclass(frozen=True, slots=True)
class TombstoneCleanup:
    attempt_id: UUID
    reservation_id: UUID


@dataclass(frozen=True, slots=True)
class SweepBatch:
    expired_active: tuple[UUID, ...]
    unknown_ids: tuple[UUID, ...]
    unknown_scores: tuple[float, ...]
    unknown_next_cursor: float | None
    cleaned: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class RebuildCapUpdate:
    scope: Literal["KEY", "GROUP"]
    resource_id: UUID
    inflight: int = 0
    req: int = 0
    tokens: int = 0
    win_start_ms: int = 0


@dataclass(frozen=True, slots=True)
class RebuildSeed:
    kind: Literal["ACTIVE", "UNKNOWN", "SETTLED_REPLAY"]
    attempt_id: UUID
    reservation_id: UUID
    routing: ReservationRouting
    lease_fields: Mapping[str, str]
    lease_until_ms: int
    deadline_ms: int
    retention_until_ms: int | None = None
    cap_updates: tuple[RebuildCapUpdate, ...] = ()


@dataclass(frozen=True, slots=True)
class RebuildSeedResult:
    gen: int
    applied: int


@dataclass(frozen=True, slots=True)
class RebuildState:
    gen: int
    recovery_id: str
    state: str


@dataclass(frozen=True, slots=True)
class LeaderResult:
    acquired: bool = False
    renewed: bool = False
    released: bool = False


def _ms(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("deadline_at must be timezone-aware")
    return int(value.timestamp() * 1000)


def _uuid(value: UUID | str) -> str:
    return str(value)


def _routing_from(raw: str | bytes | None) -> ReservationRouting:
    if raw is None:
        raise ModelControlRejected("MODEL_CALL_LEASE_LOST")
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ModelControlRejected("MODEL_CALL_LEASE_LOST") from exc
    return ReservationRouting.decode(raw)


class ModelControlRedisStore:
    """面向 redis-py async standalone/cluster 客户端的模型控制脚本门面。"""

    def __init__(self, client: _AsyncRedis) -> None:
        self._client = client
        self._sha: dict[str, str] = {
            name: hashlib.sha1(script.encode("utf-8")).hexdigest()
            for name, script in SCRIPTS.items()
        }

    async def preload_scripts(self) -> dict[str, str]:
        """把全部脚本 SCRIPT LOAD 到 standalone 或 cluster 的全部 master。"""
        get_nodes = getattr(self._client, "get_nodes", None)
        try:
            if callable(get_nodes):
                nodes = get_nodes()
                primaries = [
                    node for node in nodes
                    if str(getattr(node, "server_type", "primary")).lower() != "replica"
                ]
                for node in primaries:
                    for script in SCRIPTS.values():
                        await node.execute_command("SCRIPT", "LOAD", script)
            else:
                for script in SCRIPTS.values():
                    await self._client.execute_command("SCRIPT", "LOAD", script)
        except (RedisError, RedisClusterException, OSError) as exc:
            raise ModelControlUnavailable(type(exc).__name__) from exc
        return dict(self._sha)

    async def _call(self, name: str, keys: Sequence[str], payload: Mapping[str, Any]) -> dict[str, Any]:
        script = SCRIPTS[name]
        sha = self._sha[name]
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
        try:
            result = await self._client.execute_command(
                "EVALSHA", sha, len(keys), *keys, encoded
            )
        except RedisError as exc:
            if type(exc).__name__ != "NoScriptError":
                raise ModelControlUnavailable(type(exc).__name__) from exc
            try:
                result = await self._client.execute_command(
                    "EVAL", script, len(keys), *keys, encoded
                )
            except (RedisError, RedisClusterException, OSError) as inner:
                raise ModelControlUnavailable(type(inner).__name__) from inner
        except (RedisClusterException, OSError) as exc:
            raise ModelControlUnavailable(type(exc).__name__) from exc
        if isinstance(result, bytes):
            result = result.decode("utf-8")
        if not isinstance(result, str):
            raise ModelControlUnavailable("invalid_lua_reply")
        try:
            decoded = json.loads(result)
        except ValueError as exc:
            raise ModelControlUnavailable("invalid_lua_json") from exc
        if not isinstance(decoded, Mapping):
            raise ModelControlUnavailable("invalid_lua_reply")
        if not decoded.get("ok", False):
            code = str(decoded.get("code") or "CONTROL_UNAVAILABLE")
            reason = decoded.get("reason")
            raise ModelControlRejected(code, reason=None if reason is None else str(reason))
        return dict(decoded)

    async def reserve(self, tenant_id: str, spec: ReserveSpec) -> ReserveGrant:
        if not spec.candidates:
            raise ValueError("candidates must not be empty")
        keys: list[str] = []
        index: dict[str, int] = {}

        def add(key: str) -> int:
            if key not in index:
                keys.append(key)
                index[key] = len(keys)
            return index[key]

        base = {
            "meta": add(meta_key(tenant_id)),
            "lease": add(lease_key(tenant_id, spec.call_attempt_id)),
            "reservation": add(reservation_key(tenant_id, spec.reservation_id)),
            "active": add(active_expiry_key(tenant_id)),
            "unknown_index": add(unknown_index_key(tenant_id)),
            "settled_index": add(settled_index_key(tenant_id)),
            "dispatch": add(dispatch_key(tenant_id, spec.model_id, spec.policy_hash)),
        }
        candidates_payload = []
        for candidate in spec.candidates:
            item: dict[str, Any] = {
                "deployment_id": _uuid(candidate.deployment_id),
                "credential_id": _uuid(candidate.credential_id),
                "credential_revision": candidate.credential_revision,
                "key_resource_id": _uuid(candidate.key_resource_id),
                "quota_group_id": (
                    None if candidate.quota_group_id is None else _uuid(candidate.quota_group_id)
                ),
                "weight": candidate.weight,
                "enabled": candidate.enabled,
                "key_cap_idx": add(cap_key_resource_key(tenant_id, candidate.key_resource_id)),
                "live_cred_idx": add(live_cred_key(tenant_id, candidate.credential_id)),
                "workload_idx": add(
                    workload_key(tenant_id, candidate.deployment_id, spec.workload)
                ),
                "interactive_idx": add(
                    workload_key(tenant_id, candidate.deployment_id, "INTERACTIVE")
                ),
                "background_idx": add(
                    workload_key(tenant_id, candidate.deployment_id, "BACKGROUND")
                ),
                "key_max_inflight": candidate.key_max_inflight,
                "key_rpm": candidate.key_rpm,
                "key_tpm": candidate.key_tpm,
            }
            if candidate.quota_group_id is not None:
                item["group_cap_idx"] = add(
                    cap_group_key(tenant_id, candidate.quota_group_id)
                )
                item["live_group_idx"] = add(
                    live_group_key(tenant_id, candidate.quota_group_id)
                )
                item["group_max_inflight"] = candidate.group_max_inflight
                item["group_rpm"] = candidate.group_rpm
                item["group_tpm"] = candidate.group_tpm
            candidates_payload.append(item)
        validate_script_keys(tuple(keys), tenant_id=tenant_id)
        payload = {
            "ki": base,
            "attempt_id": _uuid(spec.call_attempt_id),
            "reservation_id": _uuid(spec.reservation_id),
            "owner_type": spec.owner_type,
            "owner_id": _uuid(spec.owner_id),
            "task_actor_user_id": (
                None if spec.task_actor_user_id is None else _uuid(spec.task_actor_user_id)
            ),
            "workload": spec.workload,
            "model_id": _uuid(spec.model_id),
            "policy_hash": spec.policy_hash,
            "lease_owner": spec.lease_owner,
            "reserved_tokens": spec.reserved_tokens,
            "deadline_ms": _ms(spec.deadline_at),
            "lease_ttl_ms": spec.lease_ttl_ms,
            "dispatch_epoch_sec": spec.dispatch_epoch_sec,
            "window_ms": spec.window_ms,
            "unknown_limit": spec.unknown_limit,
            "interactive_weight": spec.interactive_weight,
            "background_weight": spec.background_weight,
            "aging_interval_sec": spec.aging_interval_sec,
            "wait_since_ms": spec.wait_since_ms,
            "candidates": candidates_payload,
        }
        reply = await self._call("RESERVE", keys, payload)
        routing = ReservationRouting.decode(str(reply["routing"]))
        return ReserveGrant(
            tenant_id=tenant_id,
            routing=routing,
            lease_owner=spec.lease_owner,
            state=str(reply["state"]),
            issued_ms=int(reply["issued_ms"]),
            lease_until_ms=int(reply["lease_until_ms"]),
            deadline_ms=int(reply["deadline_ms"]),
            reserved_tokens=int(reply["reserved_tokens"]),
            epoch=int(reply["epoch"]),
            reused=bool(reply.get("reuse")),
            dispatch_epoch=(
                None if reply.get("dispatch_epoch") is None else int(reply["dispatch_epoch"])
            ),
            dispatch_count=(
                None if reply.get("dispatch_count") is None else int(reply["dispatch_count"])
            ),
        )

    async def get_routing(
        self, tenant_id: str, reservation_id: UUID
    ) -> ReservationRouting | None:
        """按 reservation_id 一次 GET 读取最小 routing；缺失返回 None。"""
        key = reservation_key(tenant_id, reservation_id)
        validate_script_keys((key,), tenant_id=tenant_id)
        try:
            raw = await self._client.get(key)
        except (RedisError, RedisClusterException, OSError) as exc:
            raise ModelControlUnavailable(type(exc).__name__) from exc
        if raw is None:
            return None
        try:
            return _routing_from(raw)
        except (ValueError, ModelControlRejected) as exc:
            raise ModelControlUnavailable("invalid_routing") from exc

    async def get_lease_fields(
        self, tenant_id: str, call_attempt_id: UUID
    ) -> dict[str, str] | None:
        key = lease_key(tenant_id, call_attempt_id)
        validate_script_keys((key,), tenant_id=tenant_id)
        try:
            raw = await self._client.hgetall(key)
        except (RedisError, RedisClusterException, OSError) as exc:
            raise ModelControlUnavailable(type(exc).__name__) from exc
        if not raw:
            return None
        return {
            (k.decode("utf-8") if isinstance(k, bytes) else str(k)): (
                v.decode("utf-8") if isinstance(v, bytes) else str(v)
            )
            for k, v in raw.items()
        }

    async def get_lease_routing(
        self, tenant_id: str, call_attempt_id: UUID
    ) -> ReservationRouting | None:
        """内部兼容读取：按 lease hash 还原 routing（SETTLED 回退 reservation 映射）。"""
        fields = await self.get_lease_fields(tenant_id, call_attempt_id)
        if fields is None:
            return None
        if fields.get("state") == "SETTLED":
            reservation_id = fields.get("reservation_id")
            if not reservation_id:
                return None
            try:
                return await self.get_routing(tenant_id, UUID(reservation_id))
            except ValueError as exc:
                raise ModelControlUnavailable("invalid_routing") from exc
        try:
            def _uuid(name: str) -> UUID:
                return UUID(fields[name])

            owner_type = fields["owner_type"]
            task_actor = fields.get("task_actor_user_id") or None
            task_exec = fields.get("task_execution_id") or None
            quota_group = fields.get("quota_group_id") or None
            return ReservationRouting(
                call_attempt_id=call_attempt_id,
                reservation_id=_uuid("reservation_id"),
                owner_type=cast(Literal["RUN", "MEMORY_JOB", "PROBE", "TASK"], owner_type),
                owner_id=_uuid("owner_id"),
                workload=cast(Literal["INTERACTIVE", "BACKGROUND", "PROBE"], fields["workload"]),
                model_id=UUID(int=0),
                policy_hash="0" * 64,
                deployment_id=_uuid("deployment_id"),
                credential_id=_uuid("credential_id"),
                credential_revision=int(fields["credential_revision"]),
                key_resource_id=_uuid("key_resource_id"),
                quota_group_id=None if quota_group is None else UUID(quota_group),
                task_actor_user_id=None if task_actor is None else UUID(task_actor),
                task_execution_id=None if task_exec is None else UUID(task_exec),
            )
        except (KeyError, ValueError) as exc:
            raise ModelControlUnavailable("invalid_lease_fields") from exc

    async def _routing_for(
        self,
        tenant_id: str,
        *,
        attempt_id: UUID,
        routing: ReservationRouting | None,
        reservation_id: UUID | None = None,
    ) -> ReservationRouting:
        if routing is not None:
            if routing.call_attempt_id != attempt_id:
                raise ModelControlRejected("MODEL_CALL_LEASE_LOST")
            return routing
        if reservation_id is None:
            raise ValueError("reservation_id or routing is required")
        key = reservation_key(tenant_id, reservation_id)
        validate_script_keys((key,), tenant_id=tenant_id)
        try:
            raw = await self._client.get(key)
        except (RedisError, RedisClusterException, OSError) as exc:
            raise ModelControlUnavailable(type(exc).__name__) from exc
        try:
            decoded = _routing_from(raw)
        except ValueError as exc:
            raise ModelControlUnavailable("invalid_routing") from exc
        if decoded.call_attempt_id != attempt_id:
            raise ModelControlRejected("MODEL_CALL_LEASE_LOST")
        return decoded

    def _routing_keys(
        self,
        tenant_id: str,
        routing: ReservationRouting,
        *,
        settlement: bool,
    ) -> tuple[list[str], dict[str, int]]:
        keys: list[str] = []
        index: dict[str, int] = {}

        def add(key: str) -> int:
            if key not in index:
                keys.append(key)
                index[key] = len(keys)
            return index[key]

        ki = {
            "meta": add(meta_key(tenant_id)),
            "lease": add(lease_key(tenant_id, routing.call_attempt_id)),
            "reservation": add(reservation_key(tenant_id, routing.reservation_id)),
            "active": add(active_expiry_key(tenant_id)),
            "workload": add(workload_key(tenant_id, routing.deployment_id, routing.workload)),
            "live_cred": add(live_cred_key(tenant_id, routing.credential_id)),
            "key_cap": add(cap_key_resource_key(tenant_id, routing.key_resource_id)),
        }
        if routing.quota_group_id is not None:
            ki["live_group"] = add(live_group_key(tenant_id, routing.quota_group_id))
            ki["group_cap"] = add(cap_group_key(tenant_id, routing.quota_group_id))
        if settlement:
            ki["unknown_index"] = add(unknown_index_key(tenant_id))
            ki["settled_index"] = add(settled_index_key(tenant_id))
        validate_script_keys(tuple(keys), tenant_id=tenant_id)
        return keys, ki

    async def renew(
        self,
        tenant_id: str,
        *,
        call_attempt_id: UUID,
        epoch: int,
        lease_owner: str,
        lease_ttl_ms: int,
        requested_deadline_ms: int | None = None,
        routing: ReservationRouting | None = None,
        reservation_id: UUID | None = None,
    ) -> RenewGrant:
        resolved = await self._routing_for(
            tenant_id,
            attempt_id=call_attempt_id,
            routing=routing,
            reservation_id=reservation_id,
        )
        keys, ki = self._routing_keys(tenant_id, resolved, settlement=False)
        payload = {
            "ki": ki,
            "attempt_id": _uuid(call_attempt_id),
            "epoch": epoch,
            "lease_owner": lease_owner,
            "owner_type": resolved.owner_type,
            "owner_id": _uuid(resolved.owner_id),
            "task_actor_user_id": (
                None
                if resolved.task_actor_user_id is None
                else _uuid(resolved.task_actor_user_id)
            ),
            "lease_ttl_ms": lease_ttl_ms,
            "requested_deadline_ms": requested_deadline_ms,
        }
        reply = await self._call("RENEW", keys, payload)
        return RenewGrant(
            tenant_id=tenant_id,
            call_attempt_id=call_attempt_id,
            reservation_id=resolved.reservation_id,
            epoch=int(reply["epoch"]),
            lease_owner=str(reply["lease_owner"]),
            lease_until_ms=int(reply["lease_until_ms"]),
            deadline_ms=int(reply["deadline_ms"]),
            state=str(reply["state"]),
        )

    async def settle(
        self,
        tenant_id: str,
        *,
        call_attempt_id: UUID,
        epoch: int,
        lease_owner: str,
        outcome: str,
        usage: ModelTokenUsage | None = None,
        trusted_evidence: bool = False,
        retention_until_ms: int | None = None,
        routing: ReservationRouting | None = None,
        reservation_id: UUID | None = None,
    ) -> SettleResult:
        resolved = await self._routing_for(
            tenant_id,
            attempt_id=call_attempt_id,
            routing=routing,
            reservation_id=reservation_id,
        )
        keys, ki = self._routing_keys(tenant_id, resolved, settlement=True)
        payload: dict[str, Any] = {
            "ki": ki,
            "attempt_id": _uuid(call_attempt_id),
            "epoch": epoch,
            "lease_owner": lease_owner,
            "owner_type": resolved.owner_type,
            "owner_id": _uuid(resolved.owner_id),
            "task_actor_user_id": (
                None
                if resolved.task_actor_user_id is None
                else _uuid(resolved.task_actor_user_id)
            ),
            "outcome": outcome,
            "usage_input": None if usage is None else usage.input_tokens,
            "usage_output": None if usage is None else usage.output_tokens,
            "trusted_evidence": trusted_evidence,
            "retention_until_ms": retention_until_ms,
        }
        reply = await self._call("SETTLE", keys, payload)
        return SettleResult(
            tenant_id=tenant_id,
            call_attempt_id=call_attempt_id,
            state=str(reply["state"]),
            released=bool(reply.get("released", False)),
            outcome=(
                None
                if reply.get("outcome") in (None, "", "null")
                else str(reply.get("outcome"))
            ),
            retained_until_ms=(
                None
                if reply.get("retention_until_ms") is None
                else int(str(reply.get("retention_until_ms")))
            ),
            idempotent=bool(reply.get("idempotent", False)),
        )

    async def mark_unknown(
        self,
        tenant_id: str,
        *,
        call_attempt_id: UUID,
        epoch: int,
        lease_owner: str,
        routing: ReservationRouting | None = None,
        reservation_id: UUID | None = None,
    ) -> SettleResult:
        return await self.settle(
            tenant_id,
            call_attempt_id=call_attempt_id,
            epoch=epoch,
            lease_owner=lease_owner,
            outcome="UNKNOWN",
            routing=routing,
            reservation_id=reservation_id,
        )

    async def sweep_expired(
        self,
        tenant_id: str,
        *,
        limit: int = 50,
        unknown_cursor: float | None = None,
        cleanup: Sequence[TombstoneCleanup] = (),
    ) -> SweepBatch:
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be 1..1000")
        if len(cleanup) > MAX_BATCH_CLEANUP:
            raise ValueError("cleanup batch too large")
        keys = [
            meta_key(tenant_id),
            active_expiry_key(tenant_id),
            unknown_index_key(tenant_id),
            settled_index_key(tenant_id),
        ]
        cleanup_payload = []
        for item in cleanup:
            l_idx = len(keys) + 1
            keys.append(lease_key(tenant_id, item.attempt_id))
            r_idx = len(keys) + 1
            keys.append(reservation_key(tenant_id, item.reservation_id))
            cleanup_payload.append(
                {
                    "attempt_id": _uuid(item.attempt_id),
                    "lease_idx": l_idx,
                    "reservation_idx": r_idx,
                }
            )
        validate_script_keys(tuple(keys), tenant_id=tenant_id)
        payload = {
            "ki": {"meta": 1, "active": 2, "unknown_index": 3, "settled_index": 4},
            "limit": limit,
            "unknown_cursor": unknown_cursor,
            "cleanup": cleanup_payload,
        }
        reply = await self._call("SWEEP_EXPIRED", keys, payload)
        return SweepBatch(
            expired_active=tuple(UUID(str(item)) for item in _list(reply.get("expired_active"))),
            unknown_ids=tuple(UUID(str(item)) for item in _list(reply.get("unknown"))),
            unknown_scores=tuple(float(item) for item in _list(reply.get("unknown_scores"))),
            unknown_next_cursor=(
                None
                if reply.get("unknown_next_cursor") is None
                else float(reply["unknown_next_cursor"])
            ),
            cleaned=tuple(UUID(str(item)) for item in _list(reply.get("cleaned"))),
        )

    async def rebuild_begin(self, tenant_id: str, *, recovery_id: str) -> RebuildState:
        if not recovery_id.strip():
            raise ValueError("recovery_id required")
        keys = [meta_key(tenant_id)]
        validate_script_keys(tuple(keys), tenant_id=tenant_id)
        reply = await self._call("REBUILD_BEGIN", keys, {"recovery_id": recovery_id})
        return RebuildState(
            gen=int(reply["gen"]),
            recovery_id=str(reply["recovery_id"]),
            state=str(reply["state"]),
        )

    async def rebuild_seed(
        self,
        tenant_id: str,
        *,
        gen: int,
        recovery_id: str,
        seeds: Sequence[RebuildSeed],
    ) -> RebuildSeedResult:
        if not seeds:
            return RebuildSeedResult(gen=gen, applied=0)
        keys = [meta_key(tenant_id)]
        index: dict[str, int] = {}

        def add(key: str) -> int:
            if key not in index:
                keys.append(key)
                index[key] = len(keys)
            return index[key]

        payload_seeds = []
        for seed in seeds:
            routing = seed.routing
            lease_fields = dict(seed.lease_fields)
            if seed.kind in {"ACTIVE", "UNKNOWN"}:
                lease_fields.setdefault("state", "ACTIVE")
                lease_fields.setdefault("reservation_id", _uuid(seed.reservation_id))
                lease_fields.setdefault("deadline_ms", str(seed.deadline_ms))
                lease_fields.setdefault("lease_until_ms", str(seed.lease_until_ms))
            item: dict[str, Any] = {
                "kind": seed.kind,
                "attempt_id": _uuid(seed.attempt_id),
                "reservation_id": _uuid(seed.reservation_id),
                "lease_idx": add(lease_key(tenant_id, seed.attempt_id)),
                "reservation_idx": add(reservation_key(tenant_id, seed.reservation_id)),
                "lease": {str(k): str(v) for k, v in lease_fields.items()},
                "routing": routing.encode(),
                "lease_until_ms": seed.lease_until_ms,
                "deadline_ms": seed.deadline_ms,
                "retention_until_ms": seed.retention_until_ms or 0,
            }
            if seed.kind == "ACTIVE":
                item["active_idx"] = add(active_expiry_key(tenant_id))
                item["workload_idx"] = add(
                    workload_key(tenant_id, routing.deployment_id, routing.workload)
                )
            elif seed.kind == "UNKNOWN":
                item["unknown_idx"] = add(unknown_index_key(tenant_id))
            else:
                item["settled_idx"] = add(settled_index_key(tenant_id))
            if seed.kind != "SETTLED_REPLAY":
                item["live_cred_idx"] = add(
                    live_cred_key(tenant_id, routing.credential_id)
                )
                if routing.quota_group_id is not None:
                    item["live_group_idx"] = add(
                        live_group_key(tenant_id, routing.quota_group_id)
                    )
            updates = []
            for update in seed.cap_updates:
                if update.scope == "KEY":
                    cap_key = cap_key_resource_key(tenant_id, update.resource_id)
                else:
                    cap_key = cap_group_key(tenant_id, update.resource_id)
                updates.append(
                    {
                        "idx": add(cap_key),
                        "inflight": update.inflight,
                        "req": update.req,
                        "tokens": update.tokens,
                        "win_start_ms": update.win_start_ms,
                    }
                )
            if updates:
                item["cap_updates"] = updates
            payload_seeds.append(item)
        validate_script_keys(tuple(keys), tenant_id=tenant_id)
        reply = await self._call(
            "REBUILD_SEED",
            keys,
            {"gen": gen, "recovery_id": recovery_id, "seeds": payload_seeds},
        )
        return RebuildSeedResult(gen=int(reply["gen"]), applied=int(reply["applied"]))

    async def rebuild_finish(
        self, tenant_id: str, *, gen: int, recovery_id: str
    ) -> RebuildState:
        keys = [meta_key(tenant_id)]
        validate_script_keys(tuple(keys), tenant_id=tenant_id)
        reply = await self._call(
            "REBUILD_FINISH", keys, {"gen": gen, "recovery_id": recovery_id}
        )
        return RebuildState(
            gen=int(reply["gen"]),
            recovery_id=recovery_id,
            state=str(reply["state"]),
        )

    async def leader_acquire(
        self, tenant_id: str, *, loop_name: str, scope: str, owner: str, ttl_ms: int
    ) -> LeaderResult:
        if not owner or ttl_ms <= 0:
            raise ValueError("leader owner/ttl required")
        key = leader_key(tenant_id, loop_name, scope)
        validate_script_keys((key,), tenant_id=tenant_id)
        reply = await self._call_raw(
            "LEADER_ACQUIRE", (key,), (owner, str(ttl_ms))
        )
        return LeaderResult(acquired=bool(reply.get("acquired")))

    async def _call_raw(
        self, name: str, keys: Sequence[str], argv: Sequence[str]
    ) -> dict[str, Any]:
        script = SCRIPTS[name]
        sha = self._sha[name]
        try:
            result = await self._client.execute_command(
                "EVALSHA", sha, len(keys), *keys, *argv
            )
        except RedisError as exc:
            if type(exc).__name__ != "NoScriptError":
                raise ModelControlUnavailable(type(exc).__name__) from exc
            try:
                result = await self._client.execute_command(
                    "EVAL", script, len(keys), *keys, *argv
                )
            except (RedisError, RedisClusterException, OSError) as inner:
                raise ModelControlUnavailable(type(inner).__name__) from inner
        except (RedisClusterException, OSError) as exc:
            raise ModelControlUnavailable(type(exc).__name__) from exc
        if isinstance(result, bytes):
            result = result.decode("utf-8")
        if not isinstance(result, str):
            raise ModelControlUnavailable("invalid_lua_reply")
        try:
            decoded = json.loads(result)
        except ValueError as exc:
            raise ModelControlUnavailable("invalid_lua_json") from exc
        if not isinstance(decoded, Mapping):
            raise ModelControlUnavailable("invalid_lua_reply")
        if not decoded.get("ok", False):
            raise ModelControlRejected(str(decoded.get("code") or "CONTROL_UNAVAILABLE"))
        return dict(decoded)

    async def leader_renew(
        self, tenant_id: str, *, loop_name: str, scope: str, owner: str, ttl_ms: int
    ) -> LeaderResult:
        key = leader_key(tenant_id, loop_name, scope)
        validate_script_keys((key,), tenant_id=tenant_id)
        reply = await self._call_raw(
            "LEADER_RENEW", (key,), (owner, str(ttl_ms))
        )
        return LeaderResult(renewed=bool(reply.get("renewed")))

    async def leader_release(
        self, tenant_id: str, *, loop_name: str, scope: str, owner: str
    ) -> LeaderResult:
        key = leader_key(tenant_id, loop_name, scope)
        validate_script_keys((key,), tenant_id=tenant_id)
        reply = await self._call_raw("LEADER_RELEASE", (key,), (owner,))
        return LeaderResult(released=bool(reply.get("released")))

    async def aclose(self) -> None:
        close = getattr(self._client, "aclose", None)
        if close is not None:
            await close()


def _list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, Mapping):
        return list(value.values())
    return []


__all__ = [
    "Candidate",
    "LeaderResult",
    "ModelControlRedisStore",
    "ModelControlRejected",
    "ModelControlUnavailable",
    "RebuildCapUpdate",
    "RebuildSeed",
    "RebuildSeedResult",
    "RebuildState",
    "RenewGrant",
    "ReserveGrant",
    "ReserveSpec",
    "SettleResult",
    "SweepBatch",
    "TombstoneCleanup",
]
