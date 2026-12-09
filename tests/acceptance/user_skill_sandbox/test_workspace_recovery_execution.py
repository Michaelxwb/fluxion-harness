"""Chat recovery against the actual SQL ledger, real workspace and a real pwd process."""
import re
import uuid
from types import SimpleNamespace

import pytest
from muad_agent_core.sandbox import DevUnsafeRunner, SandboxPolicy, WorkspaceShellRunner, WorkspaceStore
from muad_agent_core.sandbox.workspace import WorkspaceQuotaPolicy, WorkspaceUsage
from muad_agent_runtime.application.executor import (
    ExecutorRequest,
    ExecutorRunContext,
    default_executor_factory,
)
from muad_agent_runtime.application.skill_tools import SkillToolSet, WorkspaceShellContext
from muad_agent_runtime.infrastructure.models.runtime import Conversation
from muad_agent_runtime.infrastructure.models.workspace_cleanup import CleanupPlan
from muad_agent_runtime.infrastructure.workspace_store import SqlWorkspaceMetadataStore
from muad_artifact_store import NfsArtifactStore, SkillArtifactCache
from sqlalchemy import delete

from tests.agent_runtime.test_workspace_shell_tool import _invoke_execute

from .test_workspace_store import _cleanup, _layout

pytestmark = pytest.mark.integration


async def say(context, agent, text):
    async def active():
        return False
    request = ExecutorRequest(
        agent=SimpleNamespace(id=agent),
        model=None,
        input_text=text,
        input_message_id=uuid.uuid4().hex,
        run_context=context,
        is_cancel_requested=active,
    )
    executor = await default_executor_factory(request)
    events = [event async for event in executor.run()]
    assert events[-1].type == "runner.outcome"
    return events[-1].data["final_text"]


@pytest.mark.parametrize("already_deleted", [True, False])
async def test_same_conversation_recovers_real_execute(
    tmp_path, session, session_factory, monkeypatch, already_deleted
):
    layout = _layout(tmp_path)
    monkeypatch.setenv("WORKSPACE_ROOT", str(layout.root))
    tenant, user, agent, conversation = "acc-" + uuid.uuid4().hex, uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    context = ExecutorRunContext(
        tenant_id=tenant, user_id=user, run_id=uuid.uuid4(), conversation_id=conversation
    )
    metadata = SqlWorkspaceMetadataStore(lambda: session_factory)
    store = WorkspaceStore(layout=layout, metadata=metadata, quota=WorkspaceQuotaPolicy.from_layout(layout),
                           usage=metadata, sandbox_mount=None)
    shell = WorkspaceShellRunner(store=store, runner_factory=DevUnsafeRunner,
                                policy=SandboxPolicy(dev_unsafe=True), sandbox_mount=None)
    tools = SkillToolSet(
        cache=SkillArtifactCache(NfsArtifactStore(tmp_path / "artifacts"), tmp_path / "cache"),
        skills=(),
        timeout_sec=10,
        workspace_shell=shell,
        workspace_shell_context=WorkspaceShellContext(tenant, str(user), str(agent), str(context.run_id)),
    )
    args = {"target": "workspace", "command": "pwd"}
    try:
        session.add(Conversation(id=conversation, tenant_id=tenant, user_id=user, agent_id=agent))
        await session.commit()
        lease = await store.acquire(
            tenant_id=tenant, user_id=str(user), agent_id=str(agent), execution_id="setup"
        )
        root = lease.workspace_dir
        for directory in ("pkg", "pkg2", "pkg3"):
            folder = root / "vulrep_work" / directory
            folder.mkdir(parents=True)
            (folder / "part.zip").write_bytes(b"data")
        await store.release(lease)
        await metadata.record_usage(lease.workspace_id, WorkspaceUsage(545859910, 4290))
        blocked = await _invoke_execute(tools, args, "before")
        assert blocked["error"]["code"] == "WORKSPACE_QUOTA_EXCEEDED"
        if already_deleted:
            (root / "vulrep_work/pkg/part.zip").unlink()
            response = await say(context, agent, "重新统计用量")
        else:
            listing = await say(context, agent, "帮我清理工作区")
            assert "vulrep_work" in listing
            offer = await say(context, agent, "只删 vulrep_work/pkg 里的所有 ZIP")
            actionable = re.search(r"确认清理 [0-9a-f-]{36}", offer)
            assert actionable is not None, offer
            assert (root / "vulrep_work/pkg/part.zip").is_file()
            response = await say(context, agent, actionable.group())
        assert "配额已恢复" in response
        assert not (root / "vulrep_work/pkg/part.zip").exists()
        assert all((root / "vulrep_work" / folder / "part.zip").is_file() for folder in ("pkg2", "pkg3"))
        assert await metadata.workspace_usage(lease.workspace_id) == WorkspaceUsage(8, 2)
        result = await _invoke_execute(tools, args, "retry")
        assert result["exit_code"] == 0
        assert result["stdout"].strip() == str(root)
    finally:
        await session.execute(delete(CleanupPlan).where(CleanupPlan.conversation_id == conversation))
        await session.execute(delete(Conversation).where(Conversation.id == conversation))
        await _cleanup(session, tenant)
