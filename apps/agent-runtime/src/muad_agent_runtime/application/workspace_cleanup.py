"""Persistent file cleanup authorized by a specific conversation owner."""
import uuid
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from muad_agent_core.sandbox.workspace import WorkspaceLayout, WorkspaceUnavailable
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.models.runtime import Conversation
from ..infrastructure.models.workspace_cleanup import CleanupPlan
from ..infrastructure.workspace_files import FileStamp, delete_confirmed, snapshot_file
from ..infrastructure.workspace_recovery import WorkspaceOwner, idle_workspace, recount_workspace

PLAN_LIFETIME = timedelta(minutes=10)


def scoped(
    plan_id: uuid.UUID, owner: WorkspaceOwner, conversation: uuid.UUID
) -> sa.Select[tuple[CleanupPlan]]:
    return sa.select(CleanupPlan).where(
        CleanupPlan.id == plan_id, CleanupPlan.tenant_id == owner.tenant_id,
        CleanupPlan.agent_id == owner.agent_id, CleanupPlan.user_id == owner.user_id,
        CleanupPlan.conversation_id == conversation, CleanupPlan.is_deleted.is_(False),
    ).with_for_update().execution_options(populate_existing=True)


async def preview(session: AsyncSession, owner: WorkspaceOwner, conversation: uuid.UUID,
                  layout: WorkspaceLayout, paths: list[str]) -> dict[str, Any]:
    if not 1 <= len(paths) <= 100:
        raise WorkspaceUnavailable("select between one and 100 files")
    async with idle_workspace(session, owner):
        owned = await session.scalar(sa.select(Conversation.id).where(
            Conversation.id == conversation, Conversation.user_id == owner.user_id,
            Conversation.agent_id == owner.agent_id, Conversation.tenant_id == owner.tenant_id,
            Conversation.is_deleted.is_(False),
        ))
        if owned is None:
            raise WorkspaceUnavailable("conversation unavailable")
        root = owner.directory(layout)
        files = [asdict(snapshot_file(root, path)) for path in dict.fromkeys(paths)]
        await session.execute(sa.update(CleanupPlan).where(
            CleanupPlan.conversation_id == conversation, CleanupPlan.status == "pending",
        ).values(status="superseded"))
        plan = CleanupPlan(id=uuid.uuid4(), tenant_id=owner.tenant_id, user_id=owner.user_id,
                           agent_id=owner.agent_id, conversation_id=conversation, status="pending",
                           expires_at=datetime.now(UTC) + PLAN_LIFETIME, files=files, results={})
        session.add(plan)
        return {"plan_id": str(plan.id), "paths": [f["path"] for f in files],
                "estimated_bytes": sum(f["size"] for f in files)}


async def decide(session: AsyncSession, owner: WorkspaceOwner, conversation: uuid.UUID,
                 layout: WorkspaceLayout, plan_id: uuid.UUID, *, confirm: bool) -> dict[str, Any]:
    async with idle_workspace(session, owner):
        plan = await session.scalar(scoped(plan_id, owner, conversation))
        if plan is None:
            raise WorkspaceUnavailable("cleanup plan unavailable")
        if plan.status in {"deleted", "cancelled"}:
            return {"status": plan.status, "results": dict(plan.results)}
        if plan.status != "pending" or plan.expires_at <= datetime.now(UTC):
            raise WorkspaceUnavailable("cleanup plan expired or superseded")
        if confirm:
            root = owner.directory(layout)
            plan.results = {f["path"]: delete_confirmed(root, FileStamp(**f)) for f in plan.files}
            plan.status = "deleted"
        else:
            plan.status = "cancelled"
        return {"status": plan.status, "results": dict(plan.results)}



async def confirm_and_refresh(session: AsyncSession, owner: WorkspaceOwner, conversation: uuid.UUID,
                              layout: WorkspaceLayout, plan_id: uuid.UUID) -> dict[str, Any]:
    result = await decide(session, owner, conversation, layout, plan_id, confirm=True)
    if result["status"] != "deleted":
        return result
    try:
        result["usage"] = asdict(await recount_workspace(session, owner, layout))
    except (OSError, WorkspaceUnavailable, SQLAlchemyError):
        result["usage_pending"] = True
    return result
