from __future__ import annotations

import uuid
from types import SimpleNamespace
from uuid import uuid4

import pytest
from muad_agent_runtime.application.export_ports import (
    RuntimeArtifactWritePort,
    RuntimeExecutionLookupPort,
    RuntimeSkillCatalogPort,
)
from muad_agent_runtime.application.run_submission import RunSubmissionService
from muad_agent_runtime.infrastructure.models.runtime import CanonicalEvent
from muad_agent_tools.ports import PortError
from muad_artifact_store import NfsArtifactStore
from muad_contracts import ResolvedSkill, SkillSource
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.async_tool_continuations import running_source


@pytest.mark.asyncio
async def test_export_miss_recovery_uses_only_this_submissions_own_tool_outcome(
    async_tool_database: AsyncEngine,
) -> None:
    factory, _, _, run, _ = await running_source(async_tool_database)
    lookup = RuntimeExecutionLookupPort(lambda: factory)
    async with factory() as session, session.begin():
        submission = await RunSubmissionService(lambda: factory).record_in(
            session, tenant_id=run.tenant_id, idempotency_key=str(uuid4()), endpoint="create-run",
            actor_user_id=run.user_id, run_id=run.id, conversation_id=run.conversation_id,
            request_fingerprint="sha256:" + "a" * 64,
        )

    def tool_event(seq: int, payload: dict[str, object]) -> CanonicalEvent:
        return CanonicalEvent(
            tenant_id=run.tenant_id, conversation_id=run.conversation_id, run_id=run.id,
            seq=seq, event_type="TOOL_CALL", submission_id=submission.id, payload_json=payload,
        )

    async def missed(submission_id: uuid.UUID, tenant_id: str) -> bool:
        return await lookup.prior_target_miss(
            tenant_id=tenant_id, conversation_id=run.conversation_id, run_id=run.id,
            submission_id=submission_id,
        )

    outcome = {"error_code": "EXPORT_TARGET_REQUIRED"}
    async with factory() as session, session.begin():
        session.add(tool_event(1, {
            "tool_name": "export_execution_record", "content": "EXPORT_TARGET_REQUIRED",
        }))
        session.add(tool_event(2, {"tool_name": "other", "outcome": outcome}))
    assert not await missed(submission.id, run.tenant_id)
    async with factory() as session, session.begin():
        session.add(tool_event(3, {"tool_name": "export_execution_record", "outcome": outcome}))
    assert await missed(submission.id, run.tenant_id)
    assert not await missed(uuid4(), run.tenant_id)
    assert not await missed(submission.id, "other-tenant")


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
            version=2,
            size=len(data),
        )

    async def find_artifact(
        self, *, relative_path: str, source: str
    ) -> SimpleNamespace | None:
        return self.found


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
    assert record.ref.version == 2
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
        version=3,
        size=6800,
    )
    port = RuntimeArtifactWritePort(writer)  # type: ignore[arg-type]

    record = await port.find(
        relative_path="exports/run/run.zip", source="execution-export"
    )

    assert record is not None
    assert record.ref.artifact_id == str(uuid.UUID(int=1))
    assert record.ref.version == 3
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
        risk_level="normal",
    )
    NfsArtifactStore(tmp_path).write(skill.storage_key, data)

    port = RuntimeSkillCatalogPort(skills=[skill], artifact_root=tmp_path)
    package = await port.raw_package("demo")

    assert package is not None
    assert package.content == data
    assert package.checksum == checksum
    assert package.version == "1.0.0"
    assert port.artifact_id("demo") == str(skill.artifact_id)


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
        risk_level="normal",
    )
    NfsArtifactStore(tmp_path).write(skill.storage_key, b"raw-skill-zip")

    port = RuntimeSkillCatalogPort(skills=[skill], artifact_root=tmp_path)
    with pytest.raises(PortError, match="checksum"):
        await port.raw_package("demo")
