from pathlib import Path

import pytest
from muad_agent_core.sandbox.workspace import WorkspaceUnavailable
from muad_agent_runtime.infrastructure.workspace_files import (
    delete_confirmed,
    list_directory,
    snapshot_file,
)

pytestmark = pytest.mark.integration


def test_only_selected_unchanged_file_can_be_removed(tmp_path: Path):
    for directory in ("pkg", "pkg2", "pkg3"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "same.zip").write_bytes(b"content")
    assert len(list_directory(tmp_path, ".")) == 3
    selected = snapshot_file(tmp_path, "pkg/same.zip")
    assert delete_confirmed(tmp_path, selected) == "deleted"
    assert delete_confirmed(tmp_path, selected) == "absent"
    assert (tmp_path / "pkg2/same.zip").is_file()
    stamp = snapshot_file(tmp_path, "pkg3/same.zip")
    (tmp_path / "pkg3/same.zip").write_bytes(b"replacement")
    assert delete_confirmed(tmp_path, stamp) == "changed"


def test_rejects_symlinks_and_parent_paths(tmp_path: Path):
    (tmp_path / "link").symlink_to(tmp_path.parent, target_is_directory=True)
    with pytest.raises(OSError):
        snapshot_file(tmp_path, "link/out")
    with pytest.raises(WorkspaceUnavailable):
        snapshot_file(tmp_path, "../outside")
    assert list_directory(tmp_path, ".") == []


async def test_scoped_confirmation_persists_and_refresh_can_be_retried(tmp_path, monkeypatch):
    import uuid

    from muad_agent_runtime.application import workspace_cleanup as cleanup
    from muad_agent_runtime.infrastructure.models.runtime import Conversation
    from muad_agent_runtime.infrastructure.models.workspace_cleanup import CleanupPlan
    from muad_agent_runtime.infrastructure.workspace_recovery import WorkspaceOwner, recount_workspace
    from muad_common import SharedSettings
    from sqlalchemy import delete
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from tests.acceptance.user_skill_sandbox.test_workspace_store import _cleanup, _layout, _store

    engine = create_async_engine(SharedSettings().require_database_url())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    owner = WorkspaceOwner("test-" + uuid.uuid4().hex, uuid.uuid4(), uuid.uuid4())
    conversation = uuid.uuid4()
    store = _store(tmp_path, factory)
    layout = _layout(tmp_path)
    lease = await store.acquire(tenant_id=owner.tenant_id, user_id=str(owner.user_id),
                                agent_id=str(owner.agent_id), execution_id="setup")
    await store.release(lease)
    root = lease.workspace_dir
    try:
        async with factory.begin() as session:
            session.add(Conversation(id=conversation, tenant_id=owner.tenant_id, user_id=owner.user_id,
                                     agent_id=owner.agent_id))
        async with factory() as session:
            (root / "selected").write_bytes(b"old")
            (root / "keep").write_bytes(b"keep")
            async def prepare():
                row = await cleanup.preview(session, owner, conversation, layout, ["selected"])
                return uuid.UUID(row["plan_id"])
            old, current = await prepare(), await prepare()
            with pytest.raises(WorkspaceUnavailable):
                await cleanup.decide(session, owner, conversation, layout, old, confirm=True)
            with pytest.raises(WorkspaceUnavailable):
                await cleanup.decide(session, owner, uuid.uuid4(), layout, current, confirm=True)
            status = await cleanup.decide(session, owner, conversation, layout, current, confirm=False)
            assert status["status"] == "cancelled" and (root / "selected").is_file()
            current = await prepare()
            async def fail_scan(*args):
                raise WorkspaceUnavailable("storage temporarily unavailable")
            with monkeypatch.context() as patch:
                patch.setattr(cleanup, "recount_workspace", fail_scan)
                result = await cleanup.confirm_and_refresh(session, owner, conversation, layout, current)
            assert result == {"status": "deleted", "results": {"selected": "deleted"}, "usage_pending": True}
            (root / "selected").write_bytes(b"new")
            assert (await cleanup.decide(session, owner, conversation, layout, current, confirm=True))[
                "results"
            ] == result["results"]
            assert (root / "selected").read_bytes() == b"new"
            assert (await recount_workspace(session, owner, layout)).current.size_bytes == 7
    finally:
        async with factory() as session:
            await session.execute(delete(CleanupPlan).where(CleanupPlan.conversation_id == conversation))
            await session.execute(delete(Conversation).where(Conversation.id == conversation))
            await _cleanup(session, owner.tenant_id)
        await engine.dispose()
