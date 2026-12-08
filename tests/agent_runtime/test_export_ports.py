from __future__ import annotations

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
from muad_agent_tools.ports import PortError
from muad_artifact_store import NfsArtifactStore
from muad_contracts import ResolvedSkill, SkillSource


class _FakeWriter:
    def __init__(self) -> None:
        self.saved: list[dict[str, object]] = []
        self.found: SimpleNamespace | None = None

    async def save(self, data: bytes, **kwargs: object) -> SimpleNamespace:
        metadata = kwargs.get("metadata") or {}
        source = metadata.get("source", "agent") if isinstance(metadata, dict) else "agent"
        self.saved.append({"data": data, **kwargs})
        return SimpleNamespace(
            id=uuid.uuid4(),
            media_type=str(kwargs["media_type"]),
            metadata_json={"filename": kwargs["filename"], "source": source},
            checksum="sha256:" + "a" * 64,
            size=len(data),
        )

    async def find_artifact(
        self, *, relative_path: str, source: str
    ) -> SimpleNamespace | None:
        return self.found


class _FakeDraftTools:
    def __init__(self) -> None:
        self.by_id: list[str] = []
        self.by_key: list[str] = []

    async def review_archive_by_id(self, draft_id: str) -> DraftShellArchive:
        self.by_id.append(draft_id)
        return DraftShellArchive(
            draft_id=draft_id,
            revision=3,
            zip_bytes=b"draft-id-zip",
            agent_id="agent-1",
        )

    async def review_archive(self, key: str) -> DraftShellArchive:
        self.by_key.append(key)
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

    record = await port.save(
        b"payload",
        filename="run.zip",
        media_type="application/zip",
        kind="DOCUMENT",
        metadata={"source": "execution-export"},
    )

    assert record.ref.media_type == "application/zip"
    assert record.ref.filename == "run.zip"
    assert record.ref.size == 7
    assert record.metadata["source"] == "execution-export"
    assert writer.saved[0]["data"] == b"payload"


@pytest.mark.asyncio
async def test_artifact_write_port_finds_artifact() -> None:
    writer = _FakeWriter()
    writer.found = SimpleNamespace(
        id=uuid.UUID(int=1),
        media_type="application/zip",
        metadata_json={"filename": "run.zip", "source": "execution-export"},
        checksum="sha256:" + "a" * 64,
        size=6800,
    )
    port = RuntimeArtifactWritePort(writer)  # type: ignore[arg-type]

    record = await port.find(
        relative_path="exports/run/run.zip", source="execution-export"
    )

    assert record is not None
    assert record.ref.artifact_id == str(uuid.UUID(int=1))
    assert record.ref.filename == "run.zip"
    assert record.metadata["source"] == "execution-export"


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
    tools = _FakeDraftTools()
    port = RuntimeDraftPort(draft_tools=tools)  # type: ignore[arg-type]

    by_id = await port.archive(draft_id="draft-1")
    by_key = await port.archive(key="demo")

    assert by_id is not None and by_id.content == b"draft-id-zip" and by_id.revision == 3
    assert by_key is not None and by_key.content == b"key-zip" and by_key.revision == 4
    assert tools.by_id == ["draft-1"]
    assert tools.by_key == ["demo"]
