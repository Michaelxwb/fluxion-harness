from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from uuid import uuid4

import pytest
from muad_agent_core.skill.draft_shell import DraftShellArchive
from muad_agent_runtime.application.export_ports import (
    RuntimeArtifactWritePort,
    RuntimeDraftPort,
    RuntimeSkillCatalogPort,
)
from muad_agent_runtime.application.skill_tools import DraftShellContext
from muad_agent_tools.ports import PortError
from muad_artifact_store import NfsArtifactStore
from muad_contracts import ResolvedSkill, SkillSource


class _FakeWriter:
    def __init__(self) -> None:
        self.saved: list[dict[str, object]] = []

    async def save(self, data: bytes, **kwargs: object) -> SimpleNamespace:
        self.saved.append({"data": data, **kwargs})
        return SimpleNamespace(
            id=uuid.uuid4(),
            media_type=str(kwargs["media_type"]),
            metadata_json={"filename": kwargs["filename"]},
            checksum="sha256:" + "a" * 64,
            size=len(data),
        )

    async def find_registered(self, *, relative_path: str, checksum: str) -> uuid.UUID | None:
        return uuid.UUID(int=1)

    async def find_artifact(self, *, relative_path: str) -> None:
        return None


class _RacyWriter:
    def __init__(self) -> None:
        self.saved: list[dict[str, object]] = []
        self.existing: uuid.UUID | None = None
        self.row: SimpleNamespace | None = None

    async def find_registered(self, *, relative_path: str, checksum: str) -> uuid.UUID | None:
        await asyncio.sleep(0)
        return self.existing

    async def find_artifact(self, *, relative_path: str) -> SimpleNamespace | None:
        await asyncio.sleep(0)
        return self.row

    async def save(self, data: bytes, **kwargs: object) -> SimpleNamespace:
        await asyncio.sleep(0)
        row = SimpleNamespace(
            id=uuid.uuid4(),
            media_type=str(kwargs["media_type"]),
            metadata_json={"filename": kwargs["filename"]},
            checksum="sha256:" + "a" * 64,
            size=len(data),
        )
        self.saved.append({"data": data, **kwargs})
        self.existing = row.id
        self.row = row
        return row


class _FakeDraftShell:
    async def fetch_archive(self, request: object) -> DraftShellArchive:
        return DraftShellArchive(
            draft_id="draft-1",
            revision=3,
            zip_bytes=b"draft-zip",
            agent_id="agent-1",
        )


class _FakeDraftTools:
    async def review_archive(self, key: str) -> DraftShellArchive:
        return DraftShellArchive(
            draft_id="draft-key",
            revision=4,
            zip_bytes=b"key-zip",
            agent_id="agent-1",
        )


@pytest.mark.asyncio
async def test_artifact_write_port_maps_writer_result() -> None:
    writer = _FakeWriter()
    port = RuntimeArtifactWritePort(writer)  # type: ignore[arg-type]

    ref = await port.save(
        b"payload",
        filename="run.zip",
        media_type="application/zip",
        kind="DOCUMENT",
        metadata={"source": "execution-export"},
    )

    assert ref.media_type == "application/zip"
    assert ref.filename == "run.zip"
    assert ref.size == 7
    assert writer.saved[0]["data"] == b"payload"


@pytest.mark.asyncio
async def test_artifact_write_port_delegates_find_registered() -> None:
    port = RuntimeArtifactWritePort(_FakeWriter())  # type: ignore[arg-type]

    found = await port.find_registered(relative_path="exports/run.zip", checksum="sha256:x")

    assert found == uuid.UUID(int=1)


@pytest.mark.asyncio
async def test_artifact_find_or_create_is_singleflight() -> None:
    writer = _RacyWriter()
    port = RuntimeArtifactWritePort(writer)  # type: ignore[arg-type]
    call = dict(
        filename="run.zip",
        media_type="application/zip",
        kind="DOCUMENT",
        metadata={"source": "execution-export"},
        relative_path="exports/run.zip",
        checksum="sha256:" + "b" * 64,
    )

    # Two renders of the same export can embed different generated_at/timestamps,
    # so the logical path (not the content checksum) must be the dedupe key.
    results = await asyncio.gather(
        port.find_or_create(b"payload", **{**call, "checksum": "sha256:first"}),  # type: ignore[arg-type]
        port.find_or_create(b"payload", **{**call, "checksum": "sha256:second"}),  # type: ignore[arg-type]
    )

    assert len(writer.saved) == 1
    assert sorted(deduplicated for _, deduplicated in results) == [False, True]
    assert len({artifact.artifact_id for artifact, _ in results}) == 1


@pytest.mark.asyncio
async def test_skill_catalog_port_reads_raw_zip_and_checksum(tmp_path) -> None:
    data = b"raw-skill-zip"
    checksum = "sha256:" + __import__("hashlib").sha256(data).hexdigest()
    skill = ResolvedSkill(
        skill_id=uuid4(),
        artifact_id=uuid4(),
        key="demo",
        name="Demo",
        description="demo",
        version="1.0.0",
        checksum=checksum,
        storage_key="skills/demo.zip",
        source=SkillSource.ADMIN,
    )
    NfsArtifactStore(tmp_path).write(skill.storage_key, data)

    port = RuntimeSkillCatalogPort(skills=[skill], artifact_root=tmp_path)
    package = await port.raw_package("demo")

    assert package is not None
    assert package.content == data
    assert package.checksum == checksum
    assert package.version == "1.0.0"


@pytest.mark.asyncio
async def test_skill_catalog_port_rejects_checksum_mismatch(tmp_path) -> None:
    skill = ResolvedSkill(
        skill_id=uuid4(),
        artifact_id=uuid4(),
        key="demo",
        name="Demo",
        description="demo",
        version="1.0.0",
        checksum="sha256:" + "0" * 64,
        storage_key="skills/demo.zip",
        source=SkillSource.ADMIN,
    )
    NfsArtifactStore(tmp_path).write(skill.storage_key, b"raw-skill-zip")

    port = RuntimeSkillCatalogPort(skills=[skill], artifact_root=tmp_path)
    with pytest.raises(PortError, match="checksum"):
        await port.raw_package("demo")


@pytest.mark.asyncio
async def test_draft_port_supports_draft_id_and_key() -> None:
    context = DraftShellContext(
        tenant_id="tenant",
        owner_user_id=str(uuid4()),
        agent_id=str(uuid4()),
        run_id=str(uuid4()),
    )
    port = RuntimeDraftPort(
        draft_shell=_FakeDraftShell(),  # type: ignore[arg-type]
        draft_tools=_FakeDraftTools(),  # type: ignore[arg-type]
        context=context,
    )

    by_id = await port.archive(draft_id="draft-1")
    by_key = await port.archive(key="demo")

    assert by_id is not None and by_id.content == b"draft-zip" and by_id.revision == 3
    assert by_key is not None and by_key.content == b"key-zip" and by_key.revision == 4
