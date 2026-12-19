"""COMMIT 结果不确定时按稳定 Artifact ID 在新短事务里核实事实（仅异常路径）。"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Literal

import sqlalchemy as sa
from muad_logging import get_logger

from ...infrastructure.db import SessionFactoryProvider
from ...infrastructure.models.runtime import Artifact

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


__all__ = ["CommitVerification", "verify_artifacts_committed"]
