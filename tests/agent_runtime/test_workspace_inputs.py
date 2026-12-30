"""Real PostgreSQL authorization and filesystem boundaries of per-command workspace inputs."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import threading
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.attachments import workspace_inputs
from muad_agent_runtime.application.attachments.inbound import INBOUND_DOCUMENT
from muad_agent_runtime.application.attachments.workspace_inputs import WorkspaceInputPolicy, WorkspaceInputs
from muad_agent_runtime.infrastructure.db import get_engine, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Artifact, Conversation, RunRecord
from muad_agent_tools.shared.attachments import (
    ATTACHMENT_NOT_FOUND,
    ATTACHMENT_TOO_LARGE,
    ATTACHMENT_TYPE_UNSUPPORTED,
    MAX_READ_BYTES,
    AttachmentToolError,
)
from muad_artifact_store.immutable import STREAM_CHUNK_BYTES
from muad_contracts.attachments import SUPPORTED_UPLOAD_FORMATS, XLSX_MEDIA_TYPE, is_archive_media_type
from muad_contracts.enums import RunStatus

from tests.sql_capture import capture_sql

from .conftest import TenantContext

_OLD = b"key,value\n1,2\n"
_NEW = b"PK\x03\x04" + b"z" * STREAM_CHUNK_BYTES
_NAME = "../secret\n$(touch unsafe).xlsx"


@pytest.mark.unit
@pytest.mark.no_datastore
def test_frozen_policy_round_trip_and_invalid_snapshots() -> None:
    policy = WorkspaceInputPolicy()
    assert policy.max_files == 20
    assert policy.max_file_bytes == MAX_READ_BYTES
    assert policy.max_total_bytes == 2 * MAX_READ_BYTES
    assert policy.suffixes == {
        item.media_type: item.extensions[0]
        for item in SUPPORTED_UPLOAD_FORMATS
        if not is_archive_media_type(item.media_type)
    }
    snapshot = policy.to_snapshot()
    assert WorkspaceInputPolicy.from_snapshot(snapshot) == policy
    formats = {"text/csv": ".csv"}
    frozen = WorkspaceInputPolicy.from_snapshot({**snapshot, "suffixes": formats, "max_files": 1})
    formats["text/csv"] = "/escape"
    assert frozen.suffixes == {"text/csv": ".csv"} and frozen.max_files == 1
    for bad in (
        None, {}, [], {"max_files": 1}, {**snapshot, "unexpected": True},
        *({**snapshot, "max_files": value} for value in (None, True, "1", 1.0, 0, 21)),
        {**snapshot, "max_file_bytes": MAX_READ_BYTES + 1},
        {**snapshot, "max_total_bytes": 2 * MAX_READ_BYTES + 1},
        *({**snapshot, "suffixes": value} for value in (
            None, {}, [], {"text/csv": None}, {"application/zip": ".zip"},
            {"fake/type": ".csv"}, {"text/csv": "../escape"}, {"text/csv": ".xlsx"},
        )),
    ):
        with pytest.raises(ValueError):
            WorkspaceInputPolicy.from_snapshot(bad)


@dataclass(frozen=True)
class _Batch:
    reader: WorkspaceInputs
    old: Artifact
    new: Artifact
    root: Path

    @property
    def ids(self) -> tuple[uuid.UUID, ...]:
        return (self.new.id, self.old.id)


def _artifact(root: Path, run: RunRecord, *, historical: bool) -> Artifact:
    key = f"inbound/{uuid.uuid4().hex}/0" if historical else f"runs/{run.id}/attachments/{uuid.uuid4()}"
    data = _OLD if historical else _NEW
    path = root / key
    path.parent.mkdir(parents=True)
    if historical:
        path.write_bytes(data)
    else:
        retained = root / "retained"
        retained.write_bytes(data)
        path.hardlink_to(retained)
    return Artifact(
        tenant_id=run.tenant_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        user_id=None if historical else run.user_id,
        agent_id=None if historical else run.agent_id,
        artifact_type=INBOUND_DOCUMENT,
        storage_key=key,
        media_type="text/csv" if historical else XLSX_MEDIA_TYPE,
        size=len(data),
        checksum=("" if historical else "sha256:") + hashlib.sha256(data).hexdigest(),
        metadata_json={"filename": _NAME},
    )


@pytest.fixture
async def batch(tmp_path: Path, tenant: TenantContext) -> _Batch:
    root = tmp_path / "artifacts"
    owner = dict(tenant_id=tenant.tenant_id, user_id=tenant.platform_user_id, agent_id=tenant.agent_id)
    async with get_session_factory()() as session:
        conversation = Conversation(**owner)
        session.add(conversation)
        await session.flush()
        historical = RunRecord(
            **owner, conversation_id=conversation.id, status=RunStatus.COMPLETED,
            input_text="previous", trace_id=uuid.uuid4().hex,
        )
        current = RunRecord(
            **owner, conversation_id=conversation.id, status=RunStatus.RUNNING,
            input_text="now", trace_id=uuid.uuid4().hex, execution_epoch=1,
            lease_owner="current", lease_until=datetime.now(UTC) + timedelta(minutes=5),
        )
        session.add_all((historical, current))
        await session.flush()
        old = _artifact(root, historical, historical=True)
        new = _artifact(root, current, historical=False)
        session.add_all((old, new))
        await session.commit()
    reader = WorkspaceInputs(
        session_factory=get_session_factory, artifact_root=root, tenant_id=tenant.tenant_id,
        run_id=current.id, conversation_id=conversation.id, user_id=tenant.platform_user_id,
        agent_id=tenant.agent_id, lease_owner="current", execution_epoch=1, policy=WorkspaceInputPolicy(),
    )
    return _Batch(reader, old, new, root)


@pytest.fixture
def created(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    original = workspace_inputs._private_directory
    paths: list[Path] = []

    def observe(root: Path) -> Path:
        directory = original(root)
        paths.append(directory)
        return directory

    monkeypatch.setattr(workspace_inputs, "_private_directory", observe)
    return paths


async def _change(batch: _Batch, target: str, **values: object) -> None:
    table, key = {
        "old": (Artifact, batch.old.id),
        "new": (Artifact, batch.new.id),
        "source": (RunRecord, batch.old.run_id),
        "current": (RunRecord, batch.reader.run_id),
        "conversation": (Conversation, batch.reader.conversation_id),
    }[target]
    async with get_session_factory()() as session:
        await session.execute(sa.update(table).where(table.id == key).values(**values))
        await session.commit()


@pytest.mark.integration
async def test_order_and_private_files_are_scoped_to_one_call(
    batch: _Batch, monkeypatch: pytest.MonkeyPatch, created: list[Path],
) -> None:
    monkeypatch.setenv("TMPDIR", str(batch.root))
    with capture_sql(get_engine(), "runtime.artifact") as sql:
        prepare = await batch.reader.prepare(batch.ids)
        assert len(sql) == 1 and not created
        async with prepare() as directory:
            assert len(sql) == 2
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
            assert not directory.is_relative_to(batch.root)
            assert sorted(path.name for path in directory.iterdir()) == ["0.xlsx", "1.csv"]
            assert (directory / "0.xlsx").read_bytes() == _NEW
            assert (directory / "1.csv").read_bytes() == _OLD
            assert not (directory / "0.xlsx").samefile(batch.root / batch.new.storage_key)
    assert not directory.exists()
    reverse = await batch.reader.prepare(tuple(reversed(batch.ids)))
    async with reverse() as fresh:
        assert fresh != directory
        assert (fresh / "0.csv").read_bytes() == _OLD
        assert (fresh / "1.xlsx").read_bytes() == _NEW
    assert not fresh.exists()
    assert (batch.root / "retained").read_bytes() == _NEW


@pytest.mark.integration
async def test_invalid_selection_has_no_query_or_staging(batch: _Batch, created: list[Path]) -> None:
    reader = replace(batch.reader, policy=WorkspaceInputPolicy(max_files=2))
    with capture_sql(get_engine()) as sql:
        for ids, code in (
            ((), "COMMON_VALIDATION_ERROR"),
            ((batch.old.id, batch.old.id), "COMMON_VALIDATION_ERROR"),
            ((*batch.ids, uuid.uuid4()), ATTACHMENT_TOO_LARGE),
        ):
            with pytest.raises(AttachmentToolError) as error:
                await reader.prepare(ids)
            assert error.value.code == code
    assert not sql and not created


@pytest.mark.integration
async def test_missing_execution_identity_fails_before_query(batch: _Batch, created: list[Path]) -> None:
    with capture_sql(get_engine()) as sql:
        for reader in (
            replace(batch.reader, lease_owner=""), replace(batch.reader, lease_owner="  "),
            replace(batch.reader, execution_epoch=0), replace(batch.reader, execution_epoch=True),
        ):
            with pytest.raises(AttachmentToolError) as error:
                await reader.prepare(batch.ids)
            assert error.value.code == ATTACHMENT_NOT_FOUND
    assert not sql and not created


@pytest.mark.integration
async def test_byte_limits_apply_before_copy_and_allow_exact_boundary(batch: _Batch) -> None:
    maximum = len(_NEW) + len(_OLD)
    policy = WorkspaceInputPolicy(max_file_bytes=len(_NEW), max_total_bytes=maximum)
    for smaller in (
        replace(policy, max_file_bytes=len(_NEW) - 1), replace(policy, max_total_bytes=maximum - 1),
    ):
        with pytest.raises(AttachmentToolError) as error:
            await replace(batch.reader, policy=smaller).prepare(batch.ids)
        assert error.value.code == ATTACHMENT_TOO_LARGE
    prepare = await replace(batch.reader, policy=policy).prepare(batch.ids)
    async with prepare() as directory:
        assert sum(path.stat().st_size for path in directory.iterdir()) == maximum


@pytest.mark.integration
async def test_unknown_and_archive_types_are_never_mounted(batch: _Batch) -> None:
    for media_type in ("application/zip", "APPLICATION/X-ZIP-COMPRESSED", "application/octet-stream"):
        await _change(batch, "old", media_type=media_type)
        with pytest.raises(AttachmentToolError) as error:
            await batch.reader.prepare(batch.ids)
        assert error.value.code == ATTACHMENT_TYPE_UNSUPPORTED


@pytest.mark.integration
@pytest.mark.parametrize(("target", "changes"), [
    ("old", {"user_id": uuid.uuid4()}),
    ("old", {"agent_id": uuid.uuid4()}),
    ("old", {"tenant_id": "foreign"}),
    ("old", {"conversation_id": uuid.uuid4()}),
    ("old", {"artifact_type": "OUTPUT"}),
    ("old", {"artifact_type": "TOOL_RESULT"}),
    ("old", {"size": 0}),
    ("old", {"run_id": None, "task_id": uuid.uuid4()}),
    ("source", {"user_id": uuid.uuid4()}),
    ("source", {"agent_id": uuid.uuid4()}),
    ("source", {"tenant_id": "foreign"}),
    ("source", {"is_deleted": True}),
    ("conversation", {"user_id": uuid.uuid4()}),
    ("conversation", {"agent_id": uuid.uuid4()}),
    ("current", {"unattended": True}),
    ("current", {"status": RunStatus.COMPLETED}),
    ("current", {"lease_owner": None}),
    ("current", {"lease_owner": "replacement"}),
    ("current", {"execution_epoch": 0}),
    ("current", {"execution_epoch": 2}),
    ("current", {"lease_until": None}),
    ("current", {"lease_until": datetime.now(UTC) - timedelta(minutes=1)}),
    ("current", {"deadline_at": datetime.now(UTC) - timedelta(minutes=1)}),
    ("old", {"checksum": "sha256:" + "g" * 64}),
    ("old", {"checksum": "a" * 64 + "\n"}),
])
async def test_preflight_denies_whole_batch_like_a_missing_file(
    batch: _Batch, target: str, changes: dict[str, object], created: list[Path],
) -> None:
    with pytest.raises(AttachmentToolError) as missing:
        await batch.reader.prepare((uuid.uuid4(),))
    try:
        await _change(batch, target, **changes)
        with pytest.raises(AttachmentToolError) as error:
            await batch.reader.prepare(batch.ids)
        assert error.value.code == missing.value.code == ATTACHMENT_NOT_FOUND
        assert error.value.message == missing.value.message
        assert not created
    finally:
        # The tenant fixture deletes runs by tenant before deleting the referenced conversation.
        if "tenant_id" in changes:
            await _change(batch, target, tenant_id=batch.reader.tenant_id)


@pytest.mark.integration
@pytest.mark.parametrize(("target", "changes"), [
    ("old", {"is_deleted": True}),
    ("old", {"version": 2}),
    ("old", {"media_type": "text/plain"}),
    ("old", {"storage_key": "another/file"}),
    ("old", {"size": 1}),
    ("old", {"checksum": "c" * 64}),
    ("current", {"cancel_requested": True}),
    ("current", {"lease_owner": "replacement"}),
    ("current", {"execution_epoch": 2}),
    ("conversation", {"is_deleted": True}),
])
async def test_final_check_revokes_changed_selection_after_copy(
    batch: _Batch, target: str, changes: dict[str, object], created: list[Path],
) -> None:
    prepare = await batch.reader.prepare(batch.ids)
    await _change(batch, target, **changes)
    with pytest.raises(AttachmentToolError) as error:
        async with prepare():
            pytest.fail("Authorization changed before execution")
    assert error.value.code == ATTACHMENT_NOT_FOUND
    assert len(created) == 1 and not created[0].exists()


@pytest.mark.integration
async def test_historical_source_must_belong_to_the_same_conversation(batch: _Batch) -> None:
    other = Conversation(
        tenant_id=batch.reader.tenant_id, user_id=batch.reader.user_id, agent_id=batch.reader.agent_id,
    )
    async with get_session_factory()() as session:
        session.add(other)
        await session.commit()
    await _change(batch, "source", conversation_id=other.id)
    with pytest.raises(AttachmentToolError) as error:
        await batch.reader.prepare(batch.ids)
    assert error.value.code == ATTACHMENT_NOT_FOUND


@pytest.mark.integration
async def test_current_run_owner_rechecked_even_for_historical_input_only(batch: _Batch) -> None:
    prepare = await batch.reader.prepare((batch.old.id,))
    await _change(batch, "current", user_id=uuid.uuid4())
    with pytest.raises(AttachmentToolError) as error:
        async with prepare():
            pytest.fail("Changed current run owner reached the command")
    assert error.value.code == ATTACHMENT_NOT_FOUND


@pytest.mark.integration
async def test_unsafe_storage_keys_are_not_normalized(batch: _Batch, created: list[Path]) -> None:
    key = batch.old.storage_key
    for unsafe in (
        f"/{key}", f"./{key}", f"inbound/../{key}", key.replace("/", "//"),
        key.replace("/", "\\"), str(batch.root / key), "",
    ):
        await _change(batch, "old", storage_key=unsafe)
        with pytest.raises(AttachmentToolError) as error:
            prepare = await batch.reader.prepare((batch.old.id,))
            async with prepare():
                pytest.fail("Unsafe storage key reached the command")
        assert error.value.code == ATTACHMENT_NOT_FOUND
        assert str(batch.root) not in error.value.message
    assert all(not path.exists() for path in created)


@pytest.mark.integration
@pytest.mark.parametrize("failure", ["missing", "short", "corrupt", "symlink", "parent", "fifo"])
async def test_bad_second_file_discards_the_first(batch: _Batch, failure: str, created: list[Path]) -> None:
    prepare = await batch.reader.prepare(batch.ids)
    old = batch.root / batch.old.storage_key
    if failure == "parent":
        renamed = old.parent.rename(old.parent.with_name("moved"))
        old.parent.symlink_to(renamed)
    elif failure == "symlink":
        old.symlink_to(old.rename(old.with_name("linked")))
    elif failure in {"missing", "fifo"}:
        old.unlink()
        if failure == "fifo":
            os.mkfifo(old)
    else:
        old.write_bytes(_OLD[:-1] if failure == "short" else b"x" * len(_OLD))
    with pytest.raises(AttachmentToolError) as error:
        async with prepare():
            pytest.fail("Inconsistent inputs reached the command")
    assert error.value.code == ATTACHMENT_NOT_FOUND
    assert len(created) == 1 and not created[0].exists()
    assert (batch.root / batch.new.storage_key).read_bytes() == _NEW


@pytest.mark.integration
async def test_cancel_waits_for_active_copy_before_cleanup(
    batch: _Batch, monkeypatch: pytest.MonkeyPatch, created: list[Path],
) -> None:
    prepare = await batch.reader.prepare(batch.ids)
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = workspace_inputs.copy_stream_to_temp
    copied: list[str] = []

    def pause(temp: Path, source: BinaryIO, *, expected_size: int, expected_checksum: str) -> None:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=5)
        original(temp, source, expected_size=expected_size, expected_checksum=expected_checksum)
        copied.append(temp.name)

    async def enter() -> None:
        async with prepare():
            pytest.fail("Cancelled preparation reached the command")

    monkeypatch.setattr(workspace_inputs, "copy_stream_to_temp", pause)
    task = asyncio.create_task(enter())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and created[0].is_dir()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert copied == ["0.xlsx"] and not created[0].exists()


@pytest.mark.integration
async def test_storage_outage_is_distinct_and_does_not_leak_details(
    batch: _Batch, monkeypatch: pytest.MonkeyPatch, created: list[Path], caplog: pytest.LogCaptureFixture,
) -> None:
    def fail(root: Path, parts: tuple[str, ...], size: int) -> BinaryIO:
        raise OSError(f"storage unavailable: {root}/{parts} {_NAME}")

    monkeypatch.setattr(workspace_inputs, "open_output_file", fail)
    prepare = await batch.reader.prepare(batch.ids)
    with pytest.raises(AttachmentToolError) as error:
        async with prepare():
            pytest.fail("Copy failure reached the command")
    assert error.value.code == "ATTACHMENT_READ_UNAVAILABLE"
    for sensitive in (_NAME, str(batch.root), batch.new.storage_key, str(created[0]), str(batch.new.id)):
        assert sensitive not in caplog.text + error.value.message
    assert not created[0].exists()
