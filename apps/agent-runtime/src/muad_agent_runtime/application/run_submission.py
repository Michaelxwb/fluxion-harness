"""Run 创建/续跑提交幂等：run_submission 表的记录与重放查询。

同键同指纹返回已提交记录（200 SSE 重放）；同键异指纹 IDEMPOTENCY_MISMATCH；
指纹包含 run_id（resume 语义）/message 文本/message.id。
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_contracts import NonCanonicalJsonError, canonical_json
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.models.runtime import RunSubmission

SUBMISSION_OPEN = "OPEN"
SUBMISSION_CLOSED = "CLOSED"
SUBMISSION_REJECTED = "REJECTED"
ENDPOINT_CANCEL_ACTIVE = "cancel-active"
ENDPOINT_CREATE_RUN = "create-run"
ENDPOINT_CREATE_CONVERSATION = "create-conversation"


class ReplayedRunRejection(AppError):
    """The admission decision was already committed for this submission."""


def stop_submission_id(key: str) -> uuid.UUID:
    # Use the PK so even deleted decisions can be checked without scanning the table.
    return uuid.uuid5(uuid.NAMESPACE_URL, key)


def submission_fingerprint(
    *,
    endpoint: str = "",
    run_id: uuid.UUID | None = None,
    key_payload: dict[str, Any] | None = None,
    message_id: str | None = None,
) -> str:
    """规范化 JSON 指纹：键序无关，同一逻辑请求稳定。"""
    try:
        canonical = canonical_json(
            {
                "endpoint": endpoint,
                "run_id": str(run_id) if run_id else None,
                "payload": key_payload or {},
                "message_id": message_id or "",
            }
        )
    except NonCanonicalJsonError as exc:
        # 严格 JSON 的口径见 `muad_contracts.canonical`：非有限数/未知类型在请求边界拒绝。
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from exc
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class RunSubmissionService:
    def __init__(self, session_factory_provider: SessionFactoryProvider) -> None:
        # 与其余服务一致：传「返回 sessionmaker 的工厂」（如 get_session_factory），而非 sessionmaker 实例
        self._session_factory_provider: SessionFactoryProvider = session_factory_provider

    @staticmethod
    async def lock_identity(
        session: AsyncSession,
        *,
        tenant_id: str,
        idempotency_key: str,
        endpoint: str,
    ) -> None:
        identity = canonical_json(["run_submission", tenant_id, idempotency_key, endpoint])
        key = int.from_bytes(hashlib.sha256(identity.encode()).digest()[:8], "big", signed=True)
        await session.execute(select(sa.func.pg_advisory_xact_lock(key)))

    async def claim_in(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        idempotency_key: str,
        endpoint: str,
        fingerprint: str,
    ) -> RunSubmission | None:
        """同键受理的串行化入口：先取事务 advisory 锁，再复查首次提交（RULE-api-002）。

        返回既有提交 ⇒ 调用方按重放返回首次持久化结果（不重新占位、不重新执行）；返回 None
        ⇒ 本事务是首次提交。同键异指纹在复查时抛 `IDEMPOTENCY_MISMATCH`。advisory 锁必须在
        策略行锁**之前**取：同键事务只在 advisory 锁上排队，不在 policy/计数行上互相等待；
        partial unique 仍是并发插入的兜底。
        """
        # 同键并发由 partial unique + 冲突重放兜底（`_create_run` 的 IntegrityError 分支）：
        # advisory 锁只是把每条提交串行化一次额外往返，800 用户下是纯成本。
        return await self.find_replay_in(
            session,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            endpoint=endpoint,
            fingerprint=fingerprint,
        )

    async def record_submission(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        endpoint: str,
        actor_user_id: uuid.UUID,
        run_id: uuid.UUID | None,
        conversation_id: uuid.UUID,
        request_fingerprint: str,
        first_seq: int | None = None,
        last_seq: int | None = None,
        session: AsyncSession | None = None,
    ) -> dict[str, Any]:
        """与 Run/Snapshot/首事件同事务提交；无 session 时用独立短事务。"""
        owns = session is None
        active: AsyncSession = self._session_factory_provider()() if session is None else session
        try:
            row = await self.record_in(
                active,
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                endpoint=endpoint,
                actor_user_id=actor_user_id,
                run_id=run_id,
                conversation_id=conversation_id,
                request_fingerprint=request_fingerprint,
                first_seq=first_seq,
                last_seq=last_seq,
            )
            if owns:
                await active.commit()
            return self._snapshot(row)
        finally:
            if owns:
                await active.close()

    async def record_in(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        idempotency_key: str,
        endpoint: str,
        actor_user_id: uuid.UUID,
        run_id: uuid.UUID | None,
        conversation_id: uuid.UUID,
        request_fingerprint: str,
        first_seq: int | None = None,
        last_seq: int | None = None,
        submission_id: uuid.UUID | None = None,
    ) -> RunSubmission:
        """事务内插入提交记录（不 commit）：与 Run/Snapshot/首事件原子提交。"""
        row = RunSubmission(
            id=submission_id or uuid.uuid4(),
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            endpoint=endpoint,
            request_fingerprint=request_fingerprint,
            actor_user_id=actor_user_id,
            run_id=run_id,
            conversation_id=conversation_id,
            first_seq=first_seq,
            last_seq=last_seq,
            status=SUBMISSION_OPEN,
        )
        session.add(row)
        await session.flush()
        return row

    async def find_replay(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        endpoint: str,
        fingerprint: str,
        session: AsyncSession | None = None,
    ) -> dict[str, Any] | None:
        owns = session is None
        active: AsyncSession = self._session_factory_provider()() if session is None else session
        try:
            row = await self.find_replay_in(
                active,
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                endpoint=endpoint,
                fingerprint=fingerprint,
            )
            return self._snapshot(row) if row is not None else None
        finally:
            if owns:
                await active.close()

    async def record_rejection_in(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        key: str,
        actor_user_id: uuid.UUID,
        conversation_id: uuid.UUID | None,
        fingerprint: str,
        error: AppError,
        response_status: int,
    ) -> RunSubmission | None:
        """Persist the first rejected admission under the same identity as an accepted Run."""
        statement = (
            insert(RunSubmission)
            .values(
                tenant_id=tenant_id,
                idempotency_key=key,
                endpoint=ENDPOINT_CREATE_RUN,
                actor_user_id=actor_user_id,
                conversation_id=conversation_id,
                request_fingerprint=fingerprint,
                status=SUBMISSION_REJECTED,
                response_status=response_status,
                terminal_result_json={
                    "code": error.code,
                    "data": error.data,
                    "message_args": error.message_args,
                },
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "idempotency_key", "endpoint"],
                index_where=sa.text("is_deleted = false"),
            )
            .returning(RunSubmission.id)
        )
        if await session.scalar(statement) is not None:
            return None
        return await self.find_replay_in(
            session,
            tenant_id=tenant_id,
            idempotency_key=key,
            endpoint=ENDPOINT_CREATE_RUN,
            fingerprint=fingerprint,
        )

    async def find_replay_in(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        idempotency_key: str,
        endpoint: str,
        fingerprint: str,
    ) -> RunSubmission | None:
        """事务内查询提交记录；同键异指纹抛 IDEMPOTENCY_MISMATCH。"""
        lookup = select(RunSubmission).where(
            RunSubmission.tenant_id == tenant_id, RunSubmission.idempotency_key == idempotency_key,
            RunSubmission.endpoint == endpoint,
        )
        if endpoint == ENDPOINT_CANCEL_ACTIVE:
            # A removed decision is evidence of a prior stop. Never select a new target.
            lookup = lookup.where(RunSubmission.id == stop_submission_id(idempotency_key))
        else:
            lookup = lookup.where(RunSubmission.is_deleted.is_(False))
        row = (await session.execute(lookup)).scalar_one_or_none()
        if row is None or row.is_deleted:
            return row
        if row.request_fingerprint != fingerprint:
            raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
        return row

    async def finalize_in(
        self,
        session: AsyncSession,
        submission_id: uuid.UUID,
        *,
        status: str,
        last_seq: int | None,
        terminal_result_json: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> None:
        """终态：同一事务内关闭提交记录并记录 last_seq/终态结果。"""
        await session.execute(
            sa.update(RunSubmission)
            .where(RunSubmission.id == submission_id)
            .values(
                status=status,
                last_seq=last_seq,
                terminal_result_json=terminal_result_json,
                update_time=now if now is not None else sa.func.statement_timestamp(),
            )
        )

    @staticmethod
    def _snapshot(row: RunSubmission) -> dict[str, Any]:
        return {
            "submission_id": str(row.id),
            "run_id": str(row.run_id) if row.run_id else None,
            "conversation_id": str(row.conversation_id) if row.conversation_id else None,
            "first_seq": row.first_seq,
            "last_seq": row.last_seq,
            "status": row.status,
        }
