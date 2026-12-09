import asyncio
import uuid
from dataclasses import asdict
from typing import Any

from muad_agent_core.sandbox.workspace import WorkspaceUnavailable, workspace_layout_from_settings
from muad_common import process_settings
from muad_contracts.workspace_recovery import RecoveryAction
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.workspace_files import list_directory
from ..infrastructure.workspace_recovery import WorkspaceOwner, recount_workspace
from .workspace_cleanup import confirm_and_refresh, decide, preview


async def run_action(session: AsyncSession, owner: WorkspaceOwner, conversation: uuid.UUID,
                     action: RecoveryAction) -> dict[str, Any]:
    layout = workspace_layout_from_settings(process_settings())
    if action.action == "list":
        rows = await asyncio.to_thread(list_directory, owner.directory(layout), action.directory)
        start = (action.page - 1) * action.page_size
        return {"items": rows[start:start + action.page_size], "total": len(rows),
                "page": action.page, "page_size": action.page_size}
    if action.action == "recount":
        return {"usage": asdict(await recount_workspace(session, owner, layout))}
    if action.action == "preview":
        return await preview(session, owner, conversation, layout, action.paths)
    if action.plan_id is None:
        raise WorkspaceUnavailable("missing cleanup plan")
    if action.action == "confirm":
        return await confirm_and_refresh(session, owner, conversation, layout, action.plan_id)
    return await decide(session, owner, conversation, layout, action.plan_id, confirm=False)
