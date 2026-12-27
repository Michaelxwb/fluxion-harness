"""模型池 + 容量租约 + 实时凭据：Worker 的 `ModelProvider`（design §3.2.4 / §3.5.6）。

每次模型调用依次做四件事，缺一不可：

1. **按冻结池预占 BACKGROUND 容量**（Runtime API-29）：归属是 task_execution_id，按当前配置选路。
2. **仅解析获配成员**（Console API-09）：密钥只进调用内存。拒绝版本漂移或绑定错配。
3. **发请求并保持租约**：续租失约（`MODEL_CALL_LEASE_LOST`）立即取消本地请求，不把已失约的
   结果当作成功。
4. **结算**：有收尾信号才算远端确认结束；缺 usage/失败/无结论一律保守保留预占。

只对已确认没有获配的临时拒绝使用原有重试预算。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

import httpx
from muad_agent_core.agent import RunnerCancelled, RunnerDeadlineExceeded
from muad_agent_core.model import (
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelUnavailableError,
    OpenAICompatibleProvider,
)
from muad_agent_core.model.attempts import rejection_proof
from muad_agent_core.model.errors import ModelCapacityDeferred, ModelOutcomeUnknown, ProviderRateLimited
from muad_agent_core.model.model_images import (
    ImageProvider,
    has_images,
    image_call,
    input_tokens_for_reservation,
    prepared_images,
)
from muad_agent_core.model.reservation import reserve_or_release
from muad_common import process_settings
from muad_contracts import (
    CapacityReason,
    FrozenMember,
    SnapshotModel,
    TaskCallSettlement,
    TaskCapacityGrant,
    TaskCapacityOwner,
    TaskCapacityReservationRequest,
    TaskCapacitySelection,
    TaskLeaseRenewal,
)
from muad_contracts.model_pool import ModelTokenUsage, RemoteCompletionProof, SettlementOutcome
from muad_logging import get_logger
from muad_platform_sdk.types import SecretValue

from ...infrastructure.console_credentials import (
    ConsoleCredentialClient,
    CredentialResolutionError,
    ResolvedCredentials,
)
from ...infrastructure.task_capacity_client import (
    CapacityLeaseLost,
    CapacityUnavailable,
    TaskCapacityClient,
    TaskCapacityError,
)
from ...metrics import record_model_images

logger = get_logger("muad_agent_worker.application.agentic.model")

PROVIDER_NAME = "task-model-pool"


class ModelPoolError(Exception):
    """模型池无法给出可执行的 provider（确定性配置问题）：错误码直接落终态。"""

    def __init__(
        self, code: str, message: str, *, context: Mapping[str, Any] | None = None
    ) -> None:
        self.code = code
        self.context = _model_error_context(context)
        summary = _context_summary(self.context)
        super().__init__(f"{message} ({summary})" if summary else message)


def _model_error_context(context: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(context, Mapping):
        return {}
    result: dict[str, Any] = {}
    for key in ("deployment_id", "credential_id", "expected_revision", "actual_revision"):
        value = context.get(key)
        if isinstance(value, str) and value:
            result[key] = value
        elif isinstance(value, int) and not isinstance(value, bool):
            result[key] = value
    return result


def _context_summary(context: Mapping[str, Any]) -> str:
    return " ".join(f"{key}={value}" for key, value in sorted(context.items()))


def frozen_members(model: SnapshotModel) -> tuple[FrozenMember, ...]:
    """冻结池成员：`deployment_id` 优先，其余按快照顺序（顺序已是不可变的冻结事实）。"""
    try:
        members = [
            FrozenMember(
                deployment_id=entry["deployment_id"], credential_id=entry["credential_id"],
                revision=entry["revision"], weight=entry.get("weight", 1),
            )
            for entry in model.pool_members
        ]
    except (KeyError, TypeError, ValueError) as exc:
        raise ModelPoolError("CREDENTIAL_MISSING", "invalid frozen member") from exc
    preferred = model.deployment_id
    if preferred is not None:
        members.sort(key=lambda item: item.deployment_id != preferred)
    return tuple(members)


def reserved_tokens(request: ModelRequest) -> int:
    return max(1, input_tokens_for_reservation(request, process_settings) + (request.max_tokens or 0))


@dataclass(frozen=True, slots=True)
class ModelTarget:
    """一个冻结的模型引用（主模型或摘要模型）：非密钥定义 + 冻结成员。"""

    model_id: UUID
    model_name: str
    protocol: str
    params: dict[str, Any]
    members: tuple[FrozenMember, ...]

    @classmethod
    def from_snapshot(cls, model: SnapshotModel) -> ModelTarget:
        definition = model.model_json
        model_name = definition.get("model_id")
        if not isinstance(model_name, str) or not model_name:
            raise ModelPoolError("MODEL_MISSING", "frozen model has no model_id")
        protocol = definition.get("protocol")
        if protocol not in (None, "", "OPENAI"):
            raise ModelPoolError("MODEL_MISSING", f"unsupported model protocol: {protocol!r}")
        members = frozen_members(model)
        if not members:
            raise ModelPoolError("CREDENTIAL_MISSING", "frozen model has no pool member")
        params = definition.get("params")
        return cls(
            model_id=model.id,
            model_name=model_name,
            protocol=str(protocol or "OPENAI"),
            params=dict(params) if isinstance(params, dict) else {},
            members=members,
        )

    @classmethod
    def summary_from_snapshot(cls, model: SnapshotModel) -> ModelTarget | None:
        """摘要模型按冻结引用恢复；缺定义就如实返回 None（该层不跑，绝不退回主模型）。"""
        raw = model.summary_model
        if not isinstance(raw, dict):
            return None
        try:
            summary = SnapshotModel.model_validate(raw)
        except ValueError:
            return None
        try:
            return cls.from_snapshot(summary)
        except ModelPoolError:
            return None


class ProviderFactory(Protocol):
    def __call__(
        self, *, base_url: str, model: str, api_key: SecretValue, client: httpx.AsyncClient,
    ) -> ModelProvider: ...


class CapacityModelPool:
    """按 Task 身份调用模型的工厂：每次请求一个容量租约。"""

    def __init__(
        self,
        *,
        capacity: TaskCapacityClient,
        credentials: ConsoleCredentialClient,
        tenant_id: str,
        actor_user_id: UUID,
        execution_id: UUID,
        deadline_at: datetime,
        http_client: httpx.AsyncClient,
        renew_interval_sec: float | None = None,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._capacity = capacity
        self._credentials = credentials
        self._tenant_id = tenant_id
        self._actor_user_id = actor_user_id
        self._execution_id = execution_id
        self._deadline_at = deadline_at
        self._http_client = http_client
        self._renew_interval_sec = renew_interval_sec
        # 传输缝：生产用 OpenAI 兼容 provider，契约/单测注入脚本化 provider（两者都是
        # `ModelProvider`，容量/凭据/租约语义不受影响）。
        self._provider_factory = provider_factory or OpenAICompatibleProvider

    async def provider(self, target: ModelTarget) -> CapacityBoundProvider:
        return CapacityBoundProvider(pool=self, target=target)

    async def resolve(self, target: ModelTarget, member: FrozenMember) -> ResolvedCredentials:
        try:
            resolved = await self._credentials.resolve(
                tenant_id=self._tenant_id, actor_user_id=self._actor_user_id,
                execution_id=self._execution_id, model_id=target.model_id,
                deployment_id=member.deployment_id, credential_id=member.credential_id,
                expected_revision=member.revision,
            )
        except CredentialResolutionError as exc:
            context = {
                "deployment_id": str(member.deployment_id), "credential_id": str(member.credential_id),
                "expected_revision": member.revision, "actual_revision": exc.data.get("actual_revision"),
            }
            error = ModelPoolError(exc.code, str(exc), context=context)
            logger.warning(
                "agentic_model_credential_resolution_rejected",
                extra={"execution_id": str(self._execution_id), "code": exc.code, **error.context},
            )
            raise error from exc
        model = resolved.model
        if (
            model.model_id != target.model_id or model.deployment_id != member.deployment_id
            or model.credential_id != member.credential_id or model.credential_revision != member.revision
        ):
            raise ModelPoolError("MODEL_CREDENTIAL_CHANGED", "credential identity mismatch")
        return resolved

    async def reserve(
        self, request: ModelRequest, target: ModelTarget, tokens: int,
    ) -> TaskCapacitySelection:
        if datetime.now(UTC) >= self._deadline_at:
            raise RunnerDeadlineExceeded("model capacity deadline expired")
        try:
            return await self._capacity.reserve(
                tenant_id=self._tenant_id,
                actor_user_id=self._actor_user_id,
                request=TaskCapacityReservationRequest(
                    call_attempt_id=request.attempt.call_attempt_id,
                    model_id=target.model_id,
                    members=target.members,
                    owner=TaskCapacityOwner(task_execution_id=self._execution_id),
                    deadline_at=self._deadline_at,
                    reserved_tokens=tokens,
                ),
            )
        except CapacityUnavailable as exc:
            if exc.reason is None or not exc.reason.denied:
                raise ModelOutcomeUnknown() from exc
            if exc.reason == CapacityReason.REQUEST_TOO_LARGE:
                raise ModelPoolError("MODEL_CAPACITY_UNAVAILABLE", exc.reason.value) from exc
            raise ModelCapacityDeferred("model capacity unavailable") from exc
        except CapacityLeaseLost as exc:
            raise RunnerCancelled("model capacity lease lost before the call") from exc
        except TaskCapacityError as exc:
            if exc.code in ("MODEL_CREDENTIAL_CHANGED", "TASK_ACCESS_DENIED", "CREDENTIAL_MISSING"):
                raise ModelPoolError(exc.code, "frozen target rejected") from exc
            raise ModelOutcomeUnknown() from exc

    async def renew(self, grant: TaskCapacityGrant) -> TaskCapacityGrant:
        return await self._capacity.renew(
            tenant_id=self._tenant_id,
            actor_user_id=self._actor_user_id,
            reservation_id=grant.reservation_id,
            renewal=TaskLeaseRenewal(epoch=grant.epoch, deadline_at=self._deadline_at),
        )

    async def settle(
        self,
        grant: TaskCapacityGrant,
        *,
        outcome: SettlementOutcome,
        usage: ModelTokenUsage | None,
        proof: RemoteCompletionProof | None,
    ) -> None:
        try:
            release = await self._capacity.settle(
                tenant_id=self._tenant_id,
                actor_user_id=self._actor_user_id,
                reservation_id=grant.reservation_id,
                settlement=TaskCallSettlement(
                    epoch=grant.epoch,
                    outcome=outcome,
                    usage=usage,
                    remote_completion=proof,
                ),
            )
            if release.reservation_id != grant.reservation_id or (
                outcome != "UNKNOWN" and release.state != "SETTLED"
            ):
                raise ModelOutcomeUnknown()
        except TaskCapacityError as exc:
            logger.warning(
                "agentic_model_settle_failed",
                extra={"execution_id": str(self._execution_id), "code": exc.code},
            )

            raise ModelOutcomeUnknown() from exc

    def provider_for(self, resolved: ResolvedCredentials, target: ModelTarget) -> ModelProvider:
        return self._provider_factory(
            base_url=resolved.model.base_url,
            model=target.model_name,
            api_key=SecretValue(value=resolved.model.api_key, version="db"),
            client=self._http_client,
        )

    @property
    def renew_interval_sec(self) -> float | None:
        return self._renew_interval_sec


class CapacityBoundProvider:
    """一次执行的主模型 provider：每个请求预占容量、保持租约、结算。"""

    def __init__(self, *, pool: CapacityModelPool, target: ModelTarget) -> None:
        self._pool = pool
        self._target = target
        self._resolved: ResolvedCredentials | None = None
        self._inner: ModelProvider | None = None

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if not has_images(request):
            return await self._send(request)
        with image_call(request.timeout_sec):
            provider = ImageProvider(
                self._send, self._target.model_name, "",
                process_settings, record_model_images, lambda code: ModelPoolError(code, code),
            )
            return await provider.complete(request)

    async def _ensure_provider(self, index: int) -> None:
        if not 0 <= index < len(self._target.members):
            raise ModelPoolError("MODEL_CREDENTIAL_CHANGED", "invalid selected member")
        member = self._target.members[index]
        if self._resolved is None or self._resolved.model.deployment_id != member.deployment_id:
            resolved = await self._pool.resolve(self._target, member)
            self._inner = self._pool.provider_for(resolved, self._target)
            self._resolved = resolved

    async def _release_unsent(self, grant: TaskCapacityGrant) -> None:
        await self._pool.settle(grant, outcome="NOT_SENT", usage=None, proof=None)

    async def _send(self, request: ModelRequest) -> ModelResponse:
        images = prepared_images(request)
        if images is not None:
            images.remaining()
        grant = await reserve_or_release(
            self._pool.reserve(request, self._target, reserved_tokens(request)), self._release_unsent,
        )
        request.attempt.reserved = True
        try:
            if grant.lease_until <= datetime.now(UTC):
                raise ModelUnavailableError("model capacity lease expired before call")
            if images is None:
                await self._ensure_provider(grant.member_index)
            else:
                await images.wait(self._ensure_provider(grant.member_index))
                assert self._resolved is not None
                request = await images.for_endpoint(request, self._resolved.model.base_url)
            if grant.lease_until <= datetime.now(UTC):
                raise ModelUnavailableError("model capacity lease expired during preparation")
        except (asyncio.CancelledError, Exception):
            await self._release_unsent(grant)
            request.attempt.confirm("NOT_SENT")
            raise
        assert self._inner is not None
        call = asyncio.create_task(self._inner.complete(request))
        try:
            response, renewed = await self._await_with_lease(call, grant)
        except (asyncio.CancelledError, Exception) as exc:
            await _cancel(call)
            proof = rejection_proof(exc)
            await self._pool.settle(
                grant, outcome="FAILED" if proof else "UNKNOWN", usage=None, proof=proof,
            )
            if proof:
                limited = isinstance(exc, ProviderRateLimited)
                request.attempt.confirm("RATE_LIMITED" if limited else "REJECTED")
            elif not isinstance(exc, (asyncio.CancelledError, RunnerCancelled)):
                raise ModelOutcomeUnknown() from exc
            raise
        await self._settle_response(renewed, response)
        request.attempt.confirm("SUCCEEDED")
        return response

    async def _await_with_lease(
        self, call: asyncio.Task[ModelResponse], grant: TaskCapacityGrant
    ) -> tuple[ModelResponse, TaskCapacityGrant]:
        """等待请求完成；续租更新本地 lease_until，控制不可达超过已知有效期即取消本地请求。"""
        current = grant
        known_until = grant.lease_until
        while True:
            remaining = (known_until - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                await _cancel(call)
                raise RunnerCancelled("model capacity lease expired during the call")
            interval = self._pool.renew_interval_sec or _renew_interval(current)
            done, _ = await asyncio.wait({call}, timeout=min(interval, remaining))
            if call in done:
                return await call, current
            now = datetime.now(UTC)
            if now >= known_until:
                await _cancel(call)
                raise RunnerCancelled("model capacity lease expired during the call")
            try:
                async with asyncio.timeout((known_until - now).total_seconds()):
                    renewed = await self._pool.renew(current)
                current = renewed
                if renewed.lease_until > known_until:
                    known_until = renewed.lease_until
            except TimeoutError as exc:
                await _cancel(call)
                raise RunnerCancelled("model capacity lease expired during renew") from exc
            except CapacityLeaseLost as exc:
                await _cancel(call)
                raise RunnerCancelled("model capacity lease lost during the call") from exc
            except CapacityUnavailable:
                # 让路/暂时无结论：每次续租前都受已知 lease_until 约束，不把无结论当续期。
                continue
            except TaskCapacityError:
                continue

    async def _settle_response(self, grant: TaskCapacityGrant, response: ModelResponse) -> None:
        if not response.finish_reason:
            await self._pool.settle(grant, outcome="UNKNOWN", usage=None, proof=None)
            raise ModelOutcomeUnknown()
        usage = (
            ModelTokenUsage(
                input_tokens=response.input_tokens or 0,
                output_tokens=response.output_tokens or 0,
            )
            if response.input_tokens is not None and response.output_tokens is not None
            else None
        )
        await self._pool.settle(
            grant,
            outcome="SUCCEEDED",
            usage=usage,
            proof=RemoteCompletionProof(
                kind="PROVIDER_CONFIRMED",
                reference=_proof_reference(self._target.model_name, response.finish_reason),
                completed_at=datetime.now(UTC),
            ),
        )


def _renew_interval(grant: TaskCapacityGrant) -> float:
    remaining = (grant.lease_until - datetime.now(UTC)).total_seconds()
    return max(1.0, remaining / 2)


def _proof_reference(model_name: str, finish_reason: str) -> str:
    digest = hashlib.sha256(f"{model_name}:{finish_reason}".encode()).hexdigest()[:16]
    return f"{PROVIDER_NAME}:{finish_reason}:{digest}"[:256]


async def _cancel(call: asyncio.Task[Any]) -> None:
    if not call.done():
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)


__all__ = [
    "CapacityBoundProvider",
    "CapacityModelPool",
    "FrozenMember",
    "ModelPoolError",
    "ModelTarget",
    "ProviderFactory",
    "reserved_tokens",
]
