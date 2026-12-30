"""Redis model-control contracts: keys, routing identity, Lua args and error mapping.

本模块只定义非密控制字段。所有模型控制 Redis key 必须由这里的显式构造函数生成，
共享字面 hash tag ``{tenant_id}``；脚本只接收显式 KEYS，禁止调用方手拼前缀或动态派生 key。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Annotated, Any, Literal, Self
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import (
    AwareDatetime,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from .canonical import canonical_json
from .model_pool import ModelTokenUsage, RemoteCompletionProof
from .tasks import ContractModel

MODEL_CONTROL_SCHEMA = "v1"
MODEL_CONTROL_ROOT = "muad:modelctl"
MODEL_CONTROL_KEY_PREFIX = f"{MODEL_CONTROL_ROOT}:"
REDIS_CLUSTER_SLOTS = 16384
MAX_CONTROL_KEY_BYTES = 512
MAX_LUA_ARG_BYTES = 1024
MAX_ROUTING_BYTES = 2048
REQUIRED_POLICY_HASH_PATTERN = r"^[0-9a-f]{64}$"
TENANT_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
NAME_PATTERN = r"^[a-z0-9][a-z0-9_.-]{0,63}$"
WORKLOAD_VALUES = frozenset({"INTERACTIVE", "BACKGROUND", "PROBE"})
OWNER_TYPE_VALUES = frozenset({"RUN", "MEMORY_JOB", "PROBE", "TASK"})
WAKEUP_CHANNEL_TASK = "muad:task:wakeup"
WAKEUP_CHANNEL_RUNTIME_EVENTS = "muad:runtime:events"
WAKE_CHANNELS = (WAKEUP_CHANNEL_TASK, WAKEUP_CHANNEL_RUNTIME_EVENTS)
ADMIN_SETTLE_OPERATION: Literal["SETTLE_UNKNOWN"] = "SETTLE_UNKNOWN"
ADMIN_SETTLE_AUTHORIZE_ACTION = "MODEL_CALL_ADMIN_SETTLE_AUTHORIZE"
ADMIN_SETTLE_RESULT_ACTION = "MODEL_CALL_ADMIN_SETTLE_RESULT"
ADMIN_SETTLE_RESOURCE_TYPE = "MODEL_CALL"

TenantId = Annotated[StrictStr, Field(pattern=TENANT_PATTERN)]
PolicyHash = Annotated[StrictStr, Field(pattern=REQUIRED_POLICY_HASH_PATTERN)]
Workload = Literal["INTERACTIVE", "BACKGROUND", "PROBE"]
OwnerKind = Literal["RUN", "MEMORY_JOB", "PROBE", "TASK"]
PositiveMs = Annotated[StrictInt, Field(ge=0, le=(1 << 63) - 1)]


class ModelControlContract(ContractModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", hide_input_in_errors=True, allow_inf_nan=False
    )


class ModelControlState(StrEnum):
    READY = "READY"
    AUTO_RECOVERING = "AUTO_RECOVERING"


class CapacityReason(StrEnum):
    REQUEST_TOO_LARGE = "REQUEST_TOO_LARGE"
    GROUP_WINDOW = "GROUP_WINDOW"
    GROUP_BUSY = "GROUP_BUSY"
    KEY_BUSY = "KEY_BUSY"
    POOL_BUSY = "POOL_BUSY"
    WORKLOAD_SHARE = "WORKLOAD_SHARE"
    UNKNOWN_BACKLOG = "UNKNOWN_BACKLOG"
    CONTROL_BACKLOG = "CONTROL_BACKLOG"
    CONTROL_RECOVERING = "CONTROL_RECOVERING"
    CONTROL_UNAVAILABLE = "CONTROL_UNAVAILABLE"
    EVIDENCE_PENDING = "EVIDENCE_PENDING"

    @classmethod
    def parse(cls, value: object) -> Self:
        if isinstance(value, str):
            try:
                return cls(value)
            except ValueError:
                return cls.CONTROL_UNAVAILABLE
        return cls.CONTROL_UNAVAILABLE

    @property
    def denied(self) -> bool:
        """Only these replies prove the attempt did not acquire a reservation."""
        return self in {
            self.REQUEST_TOO_LARGE, self.GROUP_WINDOW, self.GROUP_BUSY, self.KEY_BUSY,
            self.POOL_BUSY, self.WORKLOAD_SHARE, self.UNKNOWN_BACKLOG, self.CONTROL_BACKLOG,
        }


class ModelAttemptRef(ModelControlContract):
    call_attempt_id: UUID
    model_id: UUID
    deadline_at: AwareDatetime


class ModelAttemptFact(ModelControlContract):
    state: Literal["ACTIVE", "UNKNOWN", "SETTLED", "UNVERIFIED"]
    outcome: Literal["NOT_SENT", "SUCCEEDED", "FAILED"] | None = None

    @model_validator(mode="after")
    def _terminal_outcome(self) -> Self:
        if (self.state == "SETTLED") != (self.outcome is not None):
            raise ValueError("only settled attempts have an outcome")
        return self


class ModelControlError(StrEnum):
    CONTROL_RECOVERING = "CONTROL_RECOVERING"
    CONTROL_UNAVAILABLE = "CONTROL_UNAVAILABLE"
    MODEL_CAPACITY_UNAVAILABLE = "MODEL_CAPACITY_UNAVAILABLE"
    MODEL_DISABLED = "MODEL_DISABLED"
    CREDENTIAL_MISSING = "CREDENTIAL_MISSING"
    MODEL_CALL_LEASE_LOST = "MODEL_CALL_LEASE_LOST"
    MODEL_WAIT_TIMEOUT = "MODEL_WAIT_TIMEOUT"
    MODEL_CALL_OUTCOME_UNKNOWN = "MODEL_CALL_OUTCOME_UNKNOWN"
    MODEL_CREDENTIAL_CHANGED = "MODEL_CREDENTIAL_CHANGED"


#: Lua/回包错误 -> 既有业务 ErrorCode 名称（contracts 不反向依赖 api-kit）。
_CONTROL_ERROR_TO_BUSINESS: Mapping[ModelControlError, str] = {
    ModelControlError.MODEL_CAPACITY_UNAVAILABLE: "MODEL_CAPACITY_UNAVAILABLE",
    ModelControlError.MODEL_DISABLED: "MODEL_DISABLED",
    ModelControlError.CREDENTIAL_MISSING: "CREDENTIAL_MISSING",
    ModelControlError.MODEL_CALL_LEASE_LOST: "MODEL_CALL_LEASE_LOST",
    ModelControlError.MODEL_WAIT_TIMEOUT: "MODEL_WAIT_TIMEOUT",
    ModelControlError.MODEL_CALL_OUTCOME_UNKNOWN: "MODEL_CALL_OUTCOME_UNKNOWN",
    ModelControlError.MODEL_CREDENTIAL_CHANGED: "MODEL_CREDENTIAL_CHANGED",
    ModelControlError.CONTROL_RECOVERING: "MODEL_CAPACITY_UNAVAILABLE",
    ModelControlError.CONTROL_UNAVAILABLE: "MODEL_CAPACITY_UNAVAILABLE",
}
_RETRYABLE_CONTROL_ERRORS = frozenset(
    {
        ModelControlError.CONTROL_RECOVERING,
        ModelControlError.CONTROL_UNAVAILABLE,
        ModelControlError.MODEL_CAPACITY_UNAVAILABLE,
        ModelControlError.MODEL_WAIT_TIMEOUT,
    }
)
FORBIDDEN_CONTROL_FIELDS = frozenset(
    {
        "apikey", "apikeydigest", "token", "accesstoken", "refreshtoken",
        "cookie", "setcookie", "authorization", "password", "clientsecret",
        "secret", "base64", "credential", "credentials", "privatekey",
    }
)


def _normalize_field_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def assert_no_secret_fields(payload: Any) -> None:
    """递归拒绝凭据/正文类字段名；控制 key/value/ARGV 只允许非密控制字段。"""
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if not isinstance(key, str) or _normalize_field_name(key) in FORBIDDEN_CONTROL_FIELDS:
                raise ValueError(f"model control payload contains forbidden field: {key!r}")
            assert_no_secret_fields(value)
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            assert_no_secret_fields(item)


def map_control_error(raw: str) -> str:
    """把 Lua 封闭错误名映射为既有业务错误码名称；未知值显式失败。"""
    if not isinstance(raw, str):
        raise ValueError("control error must be string")
    try:
        error = ModelControlError(raw.strip().upper())
    except ValueError as exc:
        raise ValueError(f"unknown model control error: {raw!r}") from exc
    return _CONTROL_ERROR_TO_BUSINESS[error]


def is_retryable_control_error(raw: str) -> bool:
    try:
        return ModelControlError(raw.strip().upper()) in _RETRYABLE_CONTROL_ERRORS
    except ValueError:
        return False


def _validate_tenant(tenant_id: str) -> str:
    if not isinstance(tenant_id, str) or not re.fullmatch(TENANT_PATTERN, tenant_id):
        raise ValueError(f"invalid model control tenant_id: {tenant_id!r}")
    return tenant_id


def _uuid_text(value: UUID | str, field: str) -> str:
    if isinstance(value, UUID):
        return str(value)
    if not isinstance(value, str):
        raise ValueError(f"{field} must be UUID or canonical UUID string")
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be canonical lowercase UUID string") from exc
    if str(parsed) != value:
        raise ValueError(f"{field} must be canonical lowercase UUID string")
    return value


def _name_text(value: str, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(NAME_PATTERN, value):
        raise ValueError(f"invalid {field}: {value!r}")
    return value


def _prefix(tenant_id: str) -> str:
    return f"{MODEL_CONTROL_KEY_PREFIX}{{{_validate_tenant(tenant_id)}}}:"


def meta_key(tenant_id: str) -> str:
    return f"{_prefix(tenant_id)}meta"


def cap_key(tenant_id: str, scope: Literal["KEY", "GROUP"], resource_id: UUID | str) -> str:
    if scope not in {"KEY", "GROUP"}:
        raise ValueError(f"invalid cap scope: {scope!r}")
    return f"{_prefix(tenant_id)}cap:{scope}:{_uuid_text(resource_id, 'resource_id')}"


def cap_key_resource_key(tenant_id: str, key_resource_id: UUID | str) -> str:
    return cap_key(tenant_id, "KEY", key_resource_id)


def cap_group_key(tenant_id: str, quota_group_id: UUID | str) -> str:
    return cap_key(tenant_id, "GROUP", quota_group_id)


def dispatch_key(tenant_id: str, model_id: UUID | str, policy_hash: str) -> str:
    if not isinstance(policy_hash, str) or not re.fullmatch(REQUIRED_POLICY_HASH_PATTERN, policy_hash):
        raise ValueError("policy_hash must be 64 lowercase hex characters")
    return f"{_prefix(tenant_id)}dispatch:{_uuid_text(model_id, 'model_id')}:{policy_hash}"


def lease_key(tenant_id: str, call_attempt_id: UUID | str) -> str:
    return f"{_prefix(tenant_id)}lease:{_uuid_text(call_attempt_id, 'call_attempt_id')}"


def settled_index_key(tenant_id: str) -> str:
    return f"{_prefix(tenant_id)}settled:index"


def reservation_key(tenant_id: str, reservation_id: UUID | str) -> str:
    return f"{_prefix(tenant_id)}reservation:{_uuid_text(reservation_id, 'reservation_id')}"


def reservation_id_for(tenant_id: str, call_attempt_id: UUID) -> UUID:
    """Deterministic reservation id for one model call attempt."""
    _validate_tenant(tenant_id)
    if not isinstance(call_attempt_id, UUID):
        raise ValueError("call_attempt_id must be UUID")
    return uuid5(
        NAMESPACE_URL,
        f"muad:model-reservation:{tenant_id}:{call_attempt_id}",
    )


def active_expiry_key(tenant_id: str) -> str:
    return f"{_prefix(tenant_id)}active:expiry"


def workload_key(
    tenant_id: str, deployment_id: UUID | str, workload: Workload
) -> str:
    if workload not in WORKLOAD_VALUES:
        raise ValueError(f"invalid workload: {workload!r}")
    return f"{_prefix(tenant_id)}workload:{_uuid_text(deployment_id, 'deployment_id')}:{workload}"


def live_cred_key(tenant_id: str, credential_id: UUID | str) -> str:
    return f"{_prefix(tenant_id)}live:cred:{_uuid_text(credential_id, 'credential_id')}"


def live_group_key(tenant_id: str, quota_group_id: UUID | str) -> str:
    return f"{_prefix(tenant_id)}live:group:{_uuid_text(quota_group_id, 'quota_group_id')}"


def unknown_index_key(tenant_id: str) -> str:
    return f"{_prefix(tenant_id)}unknown:index"


def leader_key(tenant_id: str, loop_name: str, scope: str) -> str:
    return f"{_prefix(tenant_id)}leader:{_name_text(loop_name, 'loop_name')}:{_name_text(scope, 'scope')}"


def recovery_key(tenant_id: str) -> str:
    return f"{_prefix(tenant_id)}recovery"


def recovery_leader_key(tenant_id: str) -> str:
    return leader_key(tenant_id, "model-control-recovery", "tenant")


def wake_channels() -> tuple[str, ...]:
    return WAKE_CHANNELS


def rebuild_key_inventory(tenant_id: str) -> tuple[str, ...]:
    """重建脚本的静态 key 清单（动态 attempt 级 key 由批量 KEYS 显式附加）。"""
    return validate_script_keys(
        (
            meta_key(tenant_id),
            active_expiry_key(tenant_id),
            unknown_index_key(tenant_id),
            settled_index_key(tenant_id),
            recovery_key(tenant_id),
            recovery_leader_key(tenant_id),
        ),
        tenant_id=tenant_id,
    )


def _hash_tag(key: str) -> str:
    start = key.find("{")
    end = key.find("}", start + 1) if start >= 0 else -1
    if start < 0 or end <= start + 1:
        raise ValueError(f"model control key must contain a literal hash tag: {key!r}")
    if "{" in key[end + 1 :] or "}" in key[end + 1 :]:
        raise ValueError(f"model control key contains extra braces: {key!r}")
    return key[start + 1 : end]


def _crc16_xmodem(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def redis_cluster_key_slot(key: str) -> int:
    """与 Redis Cluster CRC16/XMODEM 一致的 key slot（按字面 hash tag 计算）。"""
    return _crc16_xmodem(_hash_tag(key).encode("utf-8")) % REDIS_CLUSTER_SLOTS


_KEY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("meta", re.compile(r"meta")),
    ("cap", re.compile(r"cap:(KEY|GROUP):[0-9a-f-]{36}")),
    ("dispatch", re.compile(rf"dispatch:[0-9a-f-]{{36}}:{REQUIRED_POLICY_HASH_PATTERN[1:-1]}")),
    ("lease", re.compile(r"lease:[0-9a-f-]{36}")),
    ("settled:index", re.compile(r"settled:index")),
    ("reservation", re.compile(r"reservation:[0-9a-f-]{36}")),
    ("active:expiry", re.compile(r"active:expiry")),
    ("workload", re.compile(r"workload:[0-9a-f-]{36}:(INTERACTIVE|BACKGROUND|PROBE)")),
    ("live", re.compile(r"live:(cred|group):[0-9a-f-]{36}")),
    ("unknown:index", re.compile(r"unknown:index")),
    ("recovery", re.compile(r"recovery")),
    ("leader", re.compile(rf"leader:{NAME_PATTERN[1:-1]}:{NAME_PATTERN[1:-1]}")),
)


def parse_model_control_key(key: str) -> tuple[str, str]:
    """返回 (tenant_id, key_kind)；未知格式/伪造 hash tag 显式拒绝。"""
    if not isinstance(key, str) or not key.startswith(MODEL_CONTROL_KEY_PREFIX):
        raise ValueError(f"not a model control key: {key!r}")
    if len(key.encode("utf-8")) > MAX_CONTROL_KEY_BYTES:
        raise ValueError("model control key exceeds length bound")
    if any(char.isspace() or ord(char) < 32 for char in key):
        raise ValueError("model control key contains whitespace/control chars")
    tenant_tag = _hash_tag(key)
    if not key.startswith(f"{MODEL_CONTROL_KEY_PREFIX}{{{tenant_tag}}}:"):
        raise ValueError("model control hash tag must immediately follow root prefix")
    _validate_tenant(tenant_tag)
    suffix = key[len(f"{MODEL_CONTROL_KEY_PREFIX}{{{tenant_tag}}}:") :]
    for kind, pattern in _KEY_RULES:
        if pattern.fullmatch(suffix):
            if kind == "cap":
                return tenant_tag, f"cap:{suffix.split(':', 2)[1]}"
            if kind == "live":
                return tenant_tag, f"live:{suffix.split(':', 2)[1]}"
            return tenant_tag, kind
    raise ValueError(f"unknown model control key pattern: {key!r}")


def validate_script_keys(
    keys: Sequence[str], *, tenant_id: str | None = None
) -> tuple[str, ...]:
    """校验脚本显式 KEYS：全部已知 key、同租户 hash tag、同 CRC16 slot、无重复。"""
    if not keys:
        raise ValueError("explicit KEYS must not be empty")
    result = tuple(keys)
    if any(not isinstance(key, str) for key in result):
        raise ValueError("explicit KEYS must be strings")
    if len(set(result)) != len(result):
        raise ValueError("explicit KEYS must not contain duplicates")
    parsed = [parse_model_control_key(key) for key in result]
    tags = {tenant for tenant, _ in parsed}
    if tenant_id is not None:
        _validate_tenant(tenant_id)
        if tags != {tenant_id}:
            raise ValueError("explicit KEYS cross tenant boundary")
    if len(tags) != 1:
        raise ValueError("explicit KEYS must share one tenant hash tag")
    slots = {redis_cluster_key_slot(key) for key in result}
    if len(slots) != 1:
        raise ValueError("explicit KEYS must map to one Redis Cluster slot")
    return result


class ReservationRouting(ModelControlContract):
    """reservation 映射里的最小 routing identity（保留 Lua 真实 lease 校验所需字段）。"""

    schema_version: Literal[1] = 1
    call_attempt_id: UUID
    reservation_id: UUID
    owner_type: OwnerKind
    owner_id: UUID
    workload: Workload
    model_id: UUID
    policy_hash: PolicyHash
    deployment_id: UUID
    credential_id: UUID
    credential_revision: Annotated[StrictInt, Field(ge=1, le=(1 << 63) - 1)]
    key_resource_id: UUID
    quota_group_id: UUID | None = None
    task_actor_user_id: UUID | None = None
    task_execution_id: UUID | None = None

    @model_validator(mode="before")
    @classmethod
    def _no_secret_fields(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            assert_no_secret_fields(value)
        return value

    @model_validator(mode="after")
    def _task_identity(self) -> Self:
        if self.owner_type == "TASK":
            if self.task_actor_user_id is None or self.task_execution_id is None:
                raise ValueError("TASK routing requires task_actor_user_id and task_execution_id")
            if self.owner_id != self.task_execution_id:
                raise ValueError("TASK owner_id must equal task_execution_id")
            if self.workload != "BACKGROUND":
                raise ValueError("TASK workload must be BACKGROUND")
        elif self.task_actor_user_id is not None or self.task_execution_id is not None:
            raise ValueError("task actor/execution are only valid for TASK routing")
        return self

    def encode(self) -> str:
        raw = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        if len(raw.encode("utf-8")) > MAX_ROUTING_BYTES:
            raise ValueError("routing identity exceeds length bound")
        return raw

    @classmethod
    def decode(cls, raw: str) -> Self:
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_ROUTING_BYTES:
            raise ValueError("routing identity must be bounded string")
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise ValueError("routing identity is not valid JSON") from exc
        if not isinstance(payload, Mapping):
            raise ValueError("routing identity must be a JSON object")
        assert_no_secret_fields(payload)
        return cls.model_validate(payload)

    def script_keys(self, tenant_id: str, *, include_settlement: bool = False) -> tuple[str, ...]:
        """返回 renewal/settlement 路由所需的显式 KEYS（同 slot，无动态派生）。"""
        keys = [
            meta_key(tenant_id),
            lease_key(tenant_id, self.call_attempt_id),
            reservation_key(tenant_id, self.reservation_id),
            active_expiry_key(tenant_id),
            workload_key(tenant_id, self.deployment_id, self.workload),
            live_cred_key(tenant_id, self.credential_id),
            cap_key_resource_key(tenant_id, self.key_resource_id),
        ]
        if self.quota_group_id is not None:
            keys.extend(
                [
                    live_group_key(tenant_id, self.quota_group_id),
                    cap_group_key(tenant_id, self.quota_group_id),
                ]
            )
        if include_settlement:
            keys.extend([unknown_index_key(tenant_id), settled_index_key(tenant_id)])
        return validate_script_keys(tuple(keys), tenant_id=tenant_id)


class ModelControlRetention(ModelControlContract):
    """SETTLED tombstone 保留期：活跃/UNKNOWN/保留期 key 不得使用被动 TTL 兜底。"""

    tombstone_min_retention_ms: Annotated[StrictInt, Field(ge=1, le=(1 << 63) - 1)]
    settlement_grace_ms: Annotated[StrictInt, Field(ge=0, le=(1 << 63) - 1)]

    def retention_until_ms(self, *, settled_at_ms: int, deadline_ms: int) -> int:
        if not isinstance(settled_at_ms, int) or isinstance(settled_at_ms, bool) or settled_at_ms < 0:
            raise ValueError("settled_at_ms must be non-negative integer")
        if not isinstance(deadline_ms, int) or isinstance(deadline_ms, bool) or deadline_ms < 0:
            raise ValueError("deadline_ms must be non-negative integer")
        return max(
            settled_at_ms + self.tombstone_min_retention_ms,
            deadline_ms + self.settlement_grace_ms,
        )


class LeaseTiming(ModelControlContract):
    issued_ms: PositiveMs
    lease_until_ms: PositiveMs
    deadline_ms: PositiveMs

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if not self.issued_ms < self.lease_until_ms <= self.deadline_ms:
            raise ValueError("issued_ms < lease_until_ms <= deadline_ms required")
        return self

    def renewed_lease_until_ms(self, *, now_ms: int, lease_ttl_ms: int) -> int:
        if not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms < 0:
            raise ValueError("now_ms must be non-negative integer")
        if not isinstance(lease_ttl_ms, int) or isinstance(lease_ttl_ms, bool) or lease_ttl_ms < 1:
            raise ValueError("lease_ttl_ms must be positive integer")
        return max(self.lease_until_ms, min(now_ms + lease_ttl_ms, self.deadline_ms))


def parse_ms_field(raw: str) -> int:
    """解析 Lua/Redis 读回的毫秒时间字段；非十进制/负数显式失败，不用 0 兜底。"""
    if not isinstance(raw, str) or not raw.isdigit():
        raise ValueError(f"invalid millisecond field: {raw!r}")
    value = int(raw)
    if value > (1 << 63) - 1:
        raise ValueError("millisecond field exceeds int64 bound")
    return value


def encode_lua_arg(value: object) -> str:
    """紧凑 Lua ARGV 编码：None->空串、bool->0/1、整数/UUID/受限字符串。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        if not -(1 << 63) <= value <= (1 << 63) - 1:
            raise ValueError("Lua integer argument out of int64 range")
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        if len(value.encode("utf-8")) > MAX_LUA_ARG_BYTES:
            raise ValueError("Lua string argument exceeds length bound")
        if any(ord(char) < 32 for char in value):
            raise ValueError("Lua string argument contains control characters")
        return value
    raise TypeError(f"unsupported Lua argument type: {type(value).__name__}")


def encode_lua_args(values: Sequence[object]) -> tuple[str, ...]:
    return tuple(encode_lua_arg(value) for value in values)


def decode_lua_int(raw: str) -> int:
    if not isinstance(raw, str) or not re.fullmatch(r"-?[0-9]+", raw):
        raise ValueError(f"invalid Lua integer field: {raw!r}")
    value = int(raw)
    if not -(1 << 63) <= value <= (1 << 63) - 1:
        raise ValueError("Lua integer field out of int64 range")
    return value



AdminSettlementOutcome = Literal["SUCCEEDED", "FAILED", "NOT_SENT", "ADMIN_SETTLED"]
AdminActionId = Annotated[
    StrictStr, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
]
AdminOverrideReason = Annotated[StrictStr, Field(min_length=1, max_length=512)]


class ModelControlAdminSettlement(ModelControlContract):
    """Console 管理员对 UNKNOWN 尝试发起的管理结算输入（授权审计绑定同一份内容）。"""

    action_id: AdminActionId
    operation: Literal["SETTLE_UNKNOWN"] = "SETTLE_UNKNOWN"
    outcome: AdminSettlementOutcome
    usage: ModelTokenUsage | None = None
    remote_completion: RemoteCompletionProof | None = None
    admin_override: StrictBool = False
    override_reason: AdminOverrideReason | None = None

    @field_validator("override_reason")
    @classmethod
    def _strip_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("override_reason must not be blank")
        return stripped

    @model_validator(mode="after")
    def _settlement_authority(self) -> Self:
        if self.admin_override:
            if self.override_reason is None:
                raise ValueError("admin_override requires override_reason")
        elif self.override_reason is not None:
            raise ValueError("override_reason requires admin_override")
        if self.outcome == "NOT_SENT":
            if self.usage is not None or self.remote_completion is not None:
                raise ValueError("NOT_SENT must not carry usage/remote_completion")
            if not self.admin_override:
                raise ValueError("NOT_SENT requires explicit admin_override with reason")
        elif self.outcome == "ADMIN_SETTLED":
            if self.remote_completion is not None:
                raise ValueError("ADMIN_SETTLED must not carry remote_completion")
            if not self.admin_override:
                raise ValueError("ADMIN_SETTLED requires explicit admin_override with reason")
        elif self.remote_completion is None and not self.admin_override:
            raise ValueError("completion evidence or explicit admin_override with reason required")
        return self


class ModelControlAdminSettlementRequest(ModelControlAdminSettlement):
    """Runtime 受信 API-30 请求：绑定管理员 actor、操作类型与证据摘要。"""

    actor_user_id: UUID
    evidence_digest: PolicyHash


class ModelControlAdminSettlementResult(ModelControlContract):
    """API-30 管理结算结果：只包含已提交终态事实，不含密钥/正文。"""

    action_id: AdminActionId
    call_attempt_id: UUID
    state: Literal["SETTLED"] = "SETTLED"
    outcome: AdminSettlementOutcome
    usage: ModelTokenUsage | None = None
    settled_at: AwareDatetime
    retention_until: AwareDatetime
    released: StrictBool
    idempotent: StrictBool


def _require_admin_action_id(action_id: str) -> str:
    if not isinstance(action_id, str) or not re.fullmatch(
        r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$", action_id
    ):
        raise ValueError("invalid admin action_id")
    return action_id


def _require_admin_tenant(tenant_id: str) -> str:
    return _validate_tenant(tenant_id)


def admin_settle_evidence_digest(
    *,
    call_attempt_id: UUID,
    outcome: AdminSettlementOutcome,
    usage: ModelTokenUsage | None,
    remote_completion: RemoteCompletionProof | None,
    admin_override: bool,
    override_reason: str | None,
) -> str:
    """结算证据/覆盖内容的规范化摘要；授权审计与 Runtime 重算同源。"""
    payload = {
        "call_attempt_id": str(call_attempt_id),
        "outcome": outcome,
        "usage": None if usage is None else usage.model_dump(mode="json"),
        "remote_completion": (
            None
            if remote_completion is None
            else remote_completion.model_dump(mode="json")
        ),
        "admin_override": bool(admin_override),
        "override_reason": override_reason,
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def admin_settle_authorization_audit_id(tenant_id: str, action_id: str) -> UUID:
    """授权审计确定性主键：uuid5(tenant_id + action_id)。"""
    tenant = _require_admin_tenant(tenant_id)
    action = _require_admin_action_id(action_id)
    return uuid5(
        NAMESPACE_URL, f"muad:model-call-admin-settle:authorize:{tenant}:{action}"
    )


def admin_settle_result_audit_id(tenant_id: str, action_id: str) -> UUID:
    """结果审计确定性主键：uuid5(tenant_id + action_id + result)。"""
    tenant = _require_admin_tenant(tenant_id)
    action = _require_admin_action_id(action_id)
    return uuid5(NAMESPACE_URL, f"muad:model-call-admin-settle:result:{tenant}:{action}")


def _audit_usage_payload(usage: ModelTokenUsage | None) -> dict[str, int] | None:
    if usage is None:
        return None
    return {"input": usage.input_tokens, "output": usage.output_tokens}


def admin_settle_authorization_payload(
    *,
    action_id: str,
    call_attempt_id: UUID,
    actor_user_id: UUID,
    evidence_digest: str,
    outcome: AdminSettlementOutcome,
    usage: ModelTokenUsage | None,
    remote_completion: RemoteCompletionProof | None,
    admin_override: bool,
    override_reason: str | None,
) -> dict[str, Any]:
    """授权审计 after_json 的规范形态；Console 写入、Runtime 逐字段校验。"""
    return {
        "action_id": _require_admin_action_id(action_id),
        "operation": ADMIN_SETTLE_OPERATION,
        "call_attempt_id": str(call_attempt_id),
        "actor_user_id": str(actor_user_id),
        "evidence_digest": evidence_digest,
        "outcome": outcome,
        "usage": _audit_usage_payload(usage),
        "remote_completion": (
            None
            if remote_completion is None
            else remote_completion.model_dump(mode="json")
        ),
        "admin_override": bool(admin_override),
        "override_reason": override_reason,
    }


def admin_settle_result_payload(
    *,
    result: ModelControlAdminSettlementResult,
    actor_user_id: UUID,
    evidence_digest: str,
) -> dict[str, Any]:
    """结果审计 after_json 的规范形态（与授权绑定同一 action/actor/证据摘要）。"""
    return {
        "action_id": str(result.action_id),
        "operation": ADMIN_SETTLE_OPERATION,
        "call_attempt_id": str(result.call_attempt_id),
        "actor_user_id": str(actor_user_id),
        "evidence_digest": evidence_digest,
        "state": result.state,
        "outcome": result.outcome,
        "usage": _audit_usage_payload(result.usage),
        "settled_at": result.settled_at.isoformat(),
        "retention_until": result.retention_until.isoformat(),
        "released": bool(result.released),
        "idempotent": bool(result.idempotent),
    }

__all__ = [
    "ADMIN_SETTLE_AUTHORIZE_ACTION",
    "ADMIN_SETTLE_OPERATION",
    "ADMIN_SETTLE_RESOURCE_TYPE",
    "ADMIN_SETTLE_RESULT_ACTION",
    "FORBIDDEN_CONTROL_FIELDS",
    "MAX_CONTROL_KEY_BYTES",
    "MAX_LUA_ARG_BYTES",
    "MODEL_CONTROL_KEY_PREFIX",
    "MODEL_CONTROL_ROOT",
    "MODEL_CONTROL_SCHEMA",
    "LeaseTiming",
    "ModelControlAdminSettlement",
    "ModelControlAdminSettlementRequest",
    "ModelControlAdminSettlementResult",
    "CapacityReason",
    "ModelAttemptFact",
    "ModelAttemptRef",
    "ModelControlContract",
    "ModelControlError",
    "ModelControlRetention",
    "ModelControlState",
    "ReservationRouting",
    "WAKE_CHANNELS",
    "WAKEUP_CHANNEL_RUNTIME_EVENTS",
    "WAKEUP_CHANNEL_TASK",
    "active_expiry_key",
    "admin_settle_authorization_audit_id",
    "admin_settle_authorization_payload",
    "admin_settle_evidence_digest",
    "admin_settle_result_audit_id",
    "admin_settle_result_payload",
    "assert_no_secret_fields",
    "cap_group_key",
    "cap_key",
    "cap_key_resource_key",
    "decode_lua_int",
    "dispatch_key",
    "encode_lua_arg",
    "encode_lua_args",
    "is_retryable_control_error",
    "leader_key",
    "lease_key",
    "live_cred_key",
    "live_group_key",
    "map_control_error",
    "meta_key",
    "parse_model_control_key",
    "parse_ms_field",
    "rebuild_key_inventory",
    "recovery_key",
    "recovery_leader_key",
    "redis_cluster_key_slot",
    "reservation_id_for",
    "reservation_key",
    "settled_index_key",
    "unknown_index_key",
    "validate_script_keys",
    "wake_channels",
    "workload_key",
]
