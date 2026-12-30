"""COMMIT 结果不确定时按稳定 Artifact ID 在新短事务里核实事实（仅异常路径）。"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, NamedTuple

import sqlalchemy as sa
from muad_logging import get_logger
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ...infrastructure.db import SessionFactoryProvider
from ...infrastructure.models.runtime import Artifact, RunRecord, RunSubmission
from ..run_submission import SUBMISSION_CLOSED, SUBMISSION_OPEN, RunSubmissionService

logger = get_logger(__name__)

CommitVerification = Literal["committed", "absent", "uncertain"]


async def verify_artifacts_committed(
    session_factory: SessionFactoryProvider | None,
    artifact_ids: Sequence[uuid.UUID],
) -> CommitVerification:
    """核实异常提交的行是否已提交；无法核实时返回 ``uncertain``（调用方保留文件）。"""
    ids = tuple(dict.fromkeys(artifact_ids))
    if not ids:
        return "absent"
    if session_factory is None:
        return "uncertain"
    try:
        async with session_factory()() as session:
            found = set(
                await session.scalars(
                    sa.select(Artifact.id).where(Artifact.id.in_(ids))
                )
            )
    except Exception as exc:  # noqa: BLE001 —— 核实失败本身要显式保守处理
        logger.warning(
            "artifact_commit_verify_failed",
            extra={"artifact_count": len(ids), "error_type": type(exc).__name__},
        )
        return "uncertain"
    if not found:
        return "absent"
    if found >= set(ids):
        return "committed"
    return "uncertain"


@dataclass(frozen=True, slots=True)
class InboundCommit:
    """COMMIT 前复制的身份。异常后原会话中的 ORM 对象可能已全部过期。"""

    tenant_id: str
    endpoint: str
    key: str
    fingerprint: str
    submission_id: uuid.UUID
    actor: uuid.UUID
    run_id: uuid.UUID
    conversation_id: uuid.UUID
    first_seq: int
    files: tuple[tuple[uuid.UUID, str], ...]

    @classmethod
    def capture(cls, row: RunSubmission, files: tuple[tuple[uuid.UUID, str], ...]) -> InboundCommit:
        if row.run_id is None or row.conversation_id is None or row.first_seq is None:
            raise ValueError("missing inbound submission identity")
        return cls(
            row.tenant_id, row.endpoint, row.idempotency_key, row.request_fingerprint,
            row.id, row.actor_user_id, row.run_id, row.conversation_id, row.first_seq, files,
        )


class VerifiedCommit(NamedTuple):
    run: RunRecord
    submission: RunSubmission


async def _read_inbound_commit(
    session: AsyncSession, submissions: RunSubmissionService, expected: InboundCommit,
) -> VerifiedCommit | None:
    row = await submissions.find_replay_in(
        session, tenant_id=expected.tenant_id, endpoint=expected.endpoint,
        idempotency_key=expected.key, fingerprint=expected.fingerprint,
    )
    if (
        row is None or row.status not in (SUBMISSION_OPEN, SUBMISSION_CLOSED)
        or row.id != expected.submission_id or row.actor_user_id != expected.actor
        or row.run_id != expected.run_id or row.conversation_id != expected.conversation_id
        or row.first_seq != expected.first_seq
    ):
        return None
    rows = (await session.execute(
        sa.select(RunRecord, Artifact.id, Artifact.storage_key)
        .options(load_only(
            RunRecord.id, RunRecord.tenant_id, RunRecord.conversation_id, RunRecord.status,
            RunRecord.queue_stage, RunRecord.queue_reason, RunRecord.queued_at,
            RunRecord.queue_deadline_at, RunRecord.start_time, RunRecord.deadline_at, raiseload=True,
        ))
        .join(Artifact, Artifact.run_id == RunRecord.id)
        .where(
            RunRecord.tenant_id == expected.tenant_id, RunRecord.id == expected.run_id,
            RunRecord.user_id == expected.actor, RunRecord.conversation_id == expected.conversation_id,
            RunRecord.is_deleted.is_(False),
            Artifact.tenant_id == expected.tenant_id, Artifact.conversation_id == expected.conversation_id,
            Artifact.task_id.is_(None), Artifact.is_deleted.is_(False),
            Artifact.id.in_([uid for uid, _ in expected.files]),
        )
    )).tuples().all()
    if not rows or {(uid, key) for _, uid, key in rows} != set(expected.files):
        return None
    return VerifiedCommit(rows[0][0], row)


async def verify_inbound_commit(
    original: AsyncSession, submissions: RunSubmissionService, factory: SessionFactoryProvider,
    expected: InboundCommit, error: BaseException,
) -> VerifiedCommit | None:
    """只有整批确证才能构造回执。未命中也可能是并发提交尚不可见，保留文件。"""
    reason = "incomplete"
    try:
        await original.rollback()
        async with factory()() as session:
            verified = await _read_inbound_commit(session, submissions, expected)
        if verified is not None:
            return verified
    except Exception as exc:  # noqa: BLE001 - 核实失败与缺证共用非终局错误，保留原文件
        reason = type(exc).__name__
    logger.warning(
        "inbound_commit_unverified",
        extra={"artifact_count": len(expected.files), "error_type": type(error).__name__, "reason": reason},
    )
    return None


__all__ = ["CommitVerification", "InboundCommit", "VerifiedCommit",
           "verify_artifacts_committed", "verify_inbound_commit"]
