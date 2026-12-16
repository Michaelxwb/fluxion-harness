"""草稿测试的 workspace 租约、共享数据与 Console PG 占用互斥（TASK-013）。

不再持有跨 Shell 的 PostgreSQL 事务/advisory lock，也不依赖 Redis draft lease：
Console 在 `control.skill_draft` 专用占用字段上用同行 `FOR UPDATE` 短事务 acquire/release，
acquire 同事务返回草稿归档；本模块只负责完整操作 deadline 计算、归档缓存与目录 lease 生命周期。
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from muad_agent_core.sandbox import WorkspaceError, WorkspaceLease, WorkspaceStore
from muad_agent_core.sandbox.workspace_shell import DEFAULT_WORKSPACE_LEASE_SEC
from muad_agent_core.skill.draft_shell import (
    DRAFT_SHELL_PREP_BUDGET_SEC,
    DraftShellArchive,
    DraftShellError,
    DraftShellRequest,
)
from muad_common.draft_testing import draft_test_data_dir, prepare_draft_test_data
from muad_logging import get_logger

from .workspace_store import SessionFactoryProvider

logger = get_logger("muad_agent_runtime.draft_test_workspace")


class DraftTestOccupancyPort(Protocol):
    async def acquire_test_occupancy(
        self, request: DraftShellRequest, *, deadline_at: datetime, owner_token: str
    ) -> DraftShellArchive: ...

    async def release_test_occupancy(
        self, request: DraftShellRequest, *, owner_token: str
    ) -> None: ...


class SqlDraftTestWorkspaceStore:
    def __init__(
        self,
        workspaces: WorkspaceStore,
        session_factory_provider: SessionFactoryProvider | None = None,
        *,
        occupancy_client: DraftTestOccupancyPort | None = None,
    ) -> None:
        self._workspaces = workspaces
        self._sessions = session_factory_provider
        self._occupancy = occupancy_client

    def _occupancy_client(self) -> DraftTestOccupancyPort:
        if self._occupancy is None:
            from muad_common import process_settings

            from ..application.skill_draft_client import ConsoleDraftShellClient

            settings = process_settings()
            self._occupancy = ConsoleDraftShellClient(
                settings.console_platform_url,
                service_token=settings.internal_service_token,
            )
        return self._occupancy

    @staticmethod
    def _remaining(request: DraftShellRequest) -> float:
        deadline = request.operation_deadline_monotonic
        if deadline is None:
            return request.timeout_sec + DRAFT_SHELL_PREP_BUDGET_SEC
        return deadline - time.monotonic()

    @asynccontextmanager
    async def guard(
        self, request: DraftShellRequest
    ) -> AsyncIterator[DraftShellArchive]:
        """Console PG 占用 acquire（同事务返回归档），退出时 compare-token release。"""
        remaining = self._remaining(request)
        if remaining <= 0:
            raise DraftShellError(
                "SANDBOX_TIMEOUT", "draft test operation deadline exceeded", outcome_known=False
            )
        deadline_at = datetime.now(UTC) + timedelta(seconds=remaining)
        owner_token = uuid.uuid4().hex
        client = self._occupancy_client()
        try:
            archive = await client.acquire_test_occupancy(
                request, deadline_at=deadline_at, owner_token=owner_token
            )
        except DraftShellError:
            raise
        except (ValueError, OSError) as exc:
            raise DraftShellError(
                "COMMON_VALIDATION_ERROR", "Invalid draft test identity"
            ) from exc
        try:
            yield replace(archive, occupancy_owner_token=owner_token)
        finally:
            try:
                await client.release_test_occupancy(request, owner_token=owner_token)
            except Exception as exc:  # noqa: BLE001 - 释放失败告警，占用按 PG 期限回收
                logger.warning(
                    "draft_test_occupancy_release_failed error=%s", type(exc).__name__
                )

    @asynccontextmanager
    async def open(
        self, request: DraftShellRequest, archive: DraftShellArchive
    ) -> AsyncIterator[Path]:
        lease = await self._acquire(request, archive)
        try:
            directory = draft_test_data_dir(lease.workspace_dir, archive.draft_id).resolve()
            yield directory
        except ValueError as exc:
            raise DraftShellError("DRAFT_PATH_INVALID", str(exc)) from exc
        except OSError as exc:
            logger.warning("draft_test_directory_unavailable error=%s", type(exc).__name__)
            raise DraftShellError("WORKSPACE_UNAVAILABLE", "Draft test data is unavailable") from exc
        finally:
            await self._finish(lease)

    async def _acquire(self, request: DraftShellRequest, archive: DraftShellArchive) -> WorkspaceLease:
        def prepare(root: Path) -> None:
            prepare_draft_test_data(root, archive.draft_id, reset=request.reset_data)

        remaining = max(self._remaining(request), 0.0)
        try:
            return await self._workspaces.acquire(
                tenant_id=request.tenant_id,
                user_id=request.owner_user_id,
                agent_id=archive.agent_id,
                execution_id=request.execution_id,
                run_id=request.run_id,
                lease_sec=max(DEFAULT_WORKSPACE_LEASE_SEC, remaining + 30.0),
                prepare=prepare,
                # reset 会清空本 Draft 的测试数据，库内旧 usage 已不代表 reset 后的目录；
                # 本次放行，finish 扫描并回写新 usage，后续调用继续按配额闸门检查。
                quota_exempt=request.reset_data,
            )
        except WorkspaceError as exc:
            raise DraftShellError(exc.code, str(exc)) from exc

    async def _finish(self, lease: WorkspaceLease) -> None:
        try:
            await self._workspaces.finish(lease)
        except Exception as exc:  # noqa: BLE001 - 统计/释放失败不得覆盖测试结果
            logger.warning("draft_test_workspace_finish_failed error=%s", type(exc).__name__)


__all__ = ["DraftTestOccupancyPort", "SqlDraftTestWorkspaceStore"]
