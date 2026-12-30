"""Runtime 与 Worker 共用的工作区持权条件。绑定与事务由各宿主负责。"""

from __future__ import annotations

import uuid
from datetime import datetime

from .workspace import (
    WORKSPACE_STATE_ACTIVE,
    WorkspaceDeleting,
    WorkspaceError,
    WorkspaceLeaseRecord,
    WorkspaceUnavailable,
)

_NEXT = "GREATEST(clock_timestamp(), {}.update_time + interval '1 microsecond')"
NEXT_VERSION = _NEXT.format("workspace")
_NEXT_LEASE = _NEXT.format("workspace_lease")
_IDENTITY = """
    tenant_id = :tenant_id AND user_id = :user_id AND agent_id = :agent_id AND NOT is_deleted
"""
ACQUIRE = f"""
    INSERT INTO task.workspace (tenant_id, user_id, agent_id, last_access_time, update_time)
    VALUES (:tenant_id, :user_id, :agent_id, statement_timestamp(), statement_timestamp())
    ON CONFLICT (tenant_id, user_id, agent_id) WHERE NOT is_deleted
    DO UPDATE SET last_access_time = clock_timestamp(), update_time = {NEXT_VERSION}
    WHERE workspace.state = :active
    RETURNING id, size_bytes, file_count, update_time
"""
STATE = f"SELECT state FROM task.workspace WHERE {_IDENTITY}"
# 必须在 ACQUIRE 取得工作区锁后单独发出，等待行锁不占用租期。
ISSUE_LEASE = f"""
    INSERT INTO task.workspace_lease
        (workspace_id, execution_id, run_id, task_id, lease_until, update_time)
    VALUES (:workspace_id, :execution_id, :run_id, :task_id,
        statement_timestamp() + make_interval(secs => :lease_sec), statement_timestamp())
    ON CONFLICT (workspace_id, execution_id) WHERE NOT is_deleted
    DO UPDATE SET run_id = excluded.run_id, task_id = excluded.task_id,
        lease_until = excluded.lease_until, update_time = {_NEXT_LEASE}
    RETURNING id, execution_id, lease_until, update_time
"""
USER_USAGE = """
    SELECT COALESCE(sum(size_bytes), 0), COALESCE(sum(file_count), 0) FROM task.workspace
    WHERE tenant_id = :tenant_id AND user_id = :user_id AND NOT is_deleted
"""

_LIVE = """
    id = :lease_id AND workspace_id = :workspace_id AND execution_id = :execution_id
    AND update_time = :lease_version AND NOT is_deleted AND lease_until > statement_timestamp()
"""
RELEASE = f"""
    UPDATE task.workspace_lease SET is_deleted = true, update_time = statement_timestamp()
    WHERE {_LIVE} RETURNING id
"""
# 先锁工作区再发本语句，不能借用另一个执行取得的版本。
RESERVE_SCAN = f"""
    UPDATE task.workspace SET update_time = {NEXT_VERSION}
    WHERE id = :workspace_id AND EXISTS (SELECT 1 FROM task.workspace_lease WHERE {_LIVE})
    RETURNING update_time
"""


def _uuid(value: str | uuid.UUID, label: str) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise WorkspaceUnavailable(f"invalid workspace {label}: {value!r}") from exc


def acquire_parameters(
    tenant_id: str, user_id: str, agent_id: str, execution_id: str, lease_sec: float,
) -> dict[str, object]:
    if not tenant_id:
        raise WorkspaceUnavailable("workspace tenant_id must not be empty")
    if not execution_id:
        raise WorkspaceUnavailable("workspace execution_id must not be empty")
    if lease_sec <= 0:
        raise WorkspaceUnavailable("workspace lease_sec must be positive")
    return {
        "tenant_id": tenant_id, "user_id": _uuid(user_id, "user_id"),
        "agent_id": _uuid(agent_id, "agent_id"), "active": WORKSPACE_STATE_ACTIVE,
        "execution_id": execution_id, "lease_sec": lease_sec,
    }


def unavailable(state: str | None) -> WorkspaceError:
    if state is None:
        return WorkspaceUnavailable("workspace metadata is unavailable after upsert")
    return WorkspaceDeleting(f"workspace is not active: {state}")


def lease_record(
    workspace_id: uuid.UUID, workspace_version: datetime,
    issued: tuple[uuid.UUID, str, datetime, datetime] | None,
) -> WorkspaceLeaseRecord:
    if issued is None:
        raise WorkspaceUnavailable("workspace lease is unavailable after upsert")
    lease_id, execution_id, until, version = issued
    return WorkspaceLeaseRecord(
        id=lease_id, workspace_id=workspace_id, execution_id=execution_id, lease_until=until,
        lease_version=version, workspace_version=workspace_version,
    )


def lease_parameters(record: WorkspaceLeaseRecord) -> dict[str, object]:
    return {
        "lease_id": record.id, "workspace_id": record.workspace_id,
        "execution_id": record.execution_id, "lease_version": record.lease_version,
    }
