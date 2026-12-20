"""完成证据写入编排：session-aware 证据终态 + 可选审计/完成事实同事务（TASK-005）。

调用方持有事务时复用同一 AsyncSession（不嵌套、不 commit、不等待批处理器）；没有调用方事务时
本模块开独立短事务并在 COMMIT 成功后返回，调用方随后才可执行 Redis SETTLE。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from muad_contracts.model_pool import ModelTokenUsage
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactoryProvider, get_session_factory
from ..infrastructure.model_call_evidence import (
    EvidenceFinalization,
    EvidenceResult,
    ModelCallEvidenceStore,
)

AuditCallback = Callable[[AsyncSession], Awaitable[None]]
CompletionEvidenceRequest = EvidenceFinalization


@dataclass(frozen=True, slots=True)
class CompletionWriteResult:
    tenant_id: str
    call_attempt_id: UUID
    outcome: str
    usage: ModelTokenUsage | None
    settled_at: datetime
    retention_until: datetime
    idempotent: bool
    committed: bool


class CompletionEvidenceWriter:
    def __init__(
        self,
        store: ModelCallEvidenceStore,
        session_factory: SessionFactoryProvider | None = None,
    ) -> None:
        if not isinstance(store, ModelCallEvidenceStore):
            raise TypeError("store must be ModelCallEvidenceStore")
        self._store = store
        self._session_factory = session_factory or get_session_factory

    async def finalize(
        self,
        request: CompletionEvidenceRequest,
        *,
        session: AsyncSession | None = None,
        audit: AuditCallback | None = None,
    ) -> CompletionWriteResult:
        if session is not None:
            result = await self._write(session, request, audit)
            return _write_result(result, committed=False)
        factory = self._session_factory()
        async with factory() as owned:
            async with owned.begin():
                result = await self._write(owned, request, audit)
            return _write_result(result, committed=True)

    async def _write(
        self,
        session: AsyncSession,
        request: CompletionEvidenceRequest,
        audit: AuditCallback | None,
    ) -> EvidenceResult:
        result = await self._store.finalize(session, request)
        if audit is not None:
            await audit(session)
        return result


def _write_result(result: EvidenceResult, *, committed: bool) -> CompletionWriteResult:
    return CompletionWriteResult(
        tenant_id=result.tenant_id,
        call_attempt_id=result.call_attempt_id,
        outcome=result.outcome,
        usage=result.usage,
        settled_at=result.settled_at,
        retention_until=result.retention_until,
        idempotent=result.idempotent,
        committed=committed,
    )


__all__ = [
    "AuditCallback",
    "CompletionEvidenceRequest",
    "CompletionEvidenceWriter",
    "CompletionWriteResult",
]
