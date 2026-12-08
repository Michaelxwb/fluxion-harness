from __future__ import annotations

from uuid import UUID

import pytest
from muad_agent_core.tools import ArtifactRef, ToolCall, ToolError, ToolRegistry
from muad_agent_tools.ports import (
    DeliveryOutcome,
    DeliveryReceipt,
    DraftArchive,
    PackageArchive,
    RegisteredArtifact,
)
from muad_agent_tools.runtime.exports import (
    EXPORT_SKILL_PACKAGE_TOOL,
    SkillPackageExportTool,
    register_skill_package_export_tool,
)


def _call(**arguments: object) -> ToolCall:
    return ToolCall(call_id="call-1", name=EXPORT_SKILL_PACKAGE_TOOL, arguments=arguments)


class FakeCatalog:
    def __init__(self, package: PackageArchive | None) -> None:
        self.package = package
        self.calls: list[str] = []

    async def raw_package(self, skill_key: str) -> PackageArchive | None:
        self.calls.append(skill_key)
        return self.package


class FakeDrafts:
    def __init__(self, archive: DraftArchive | None) -> None:
        self.archive_value = archive
        self.calls: list[dict[str, object]] = []

    async def archive(self, *, draft_id: str | None = None, key: str | None = None) -> DraftArchive | None:
        self.calls.append({"draft_id": draft_id, "key": key})
        return self.archive_value


class FakeWriter:
    def __init__(self, *, existing: UUID | None = None) -> None:
        self.existing_id = existing
        self.saved: list[dict[str, object]] = []

    async def find(
        self, *, relative_path: str, source: str
    ) -> RegisteredArtifact | None:
        if self.existing_id is None:
            return None
        return RegisteredArtifact(
            ref=ArtifactRef(
                artifact_id=str(self.existing_id),
                media_type="application/zip",
                filename="demo-1.0.0.zip",
                checksum="sha256:" + "b" * 64,
                size=4100,
            ),
            metadata={
                "relative_path": relative_path,
                "source": source,
                "skill_key": "demo",
                "version": "1.0.0",
            },
        )

    async def save(
        self,
        data: bytes,
        *,
        filename: str,
        media_type: str,
        kind: str,
        metadata: object,
    ) -> RegisteredArtifact:
        self.saved.append(
            {
                "data": data,
                "filename": filename,
                "media_type": media_type,
                "kind": kind,
                "metadata": metadata,
            }
        )
        return RegisteredArtifact(
            ref=ArtifactRef(
                artifact_id=str(UUID(int=9)),
                media_type=media_type,
                filename=filename,
                checksum="sha256:" + "b" * 64,
                size=len(data),
            ),
            metadata=dict(metadata),  # type: ignore[arg-type]
        )


class FakeDelivery:
    def __init__(self, outcome: DeliveryOutcome = DeliveryOutcome.DELIVERED) -> None:
        self.outcome = outcome
        self.artifacts: list[ArtifactRef] = []

    async def deliver_registered(self, artifact: ArtifactRef) -> DeliveryReceipt:
        self.artifacts.append(artifact)
        return DeliveryReceipt(
            outcome=self.outcome,
            artifact_id=artifact.artifact_id,
            text="ok",
            fallback_url="https://example.invalid/x" if self.outcome is DeliveryOutcome.DEGRADED else None,
        )


def _toolset(
    *,
    catalog: FakeCatalog | None = None,
    drafts: FakeDrafts | None = None,
    writer: FakeWriter | None = None,
    delivery: FakeDelivery | None = None,
) -> SkillPackageExportTool:
    return SkillPackageExportTool(
        tenant_id="tenant",
        catalog=catalog or FakeCatalog(None),  # type: ignore[arg-type]
        drafts=drafts or FakeDrafts(None),  # type: ignore[arg-type]
        writer=writer or FakeWriter(),  # type: ignore[arg-type]
        delivery=delivery or FakeDelivery(),  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_skill_package_exports_raw_zip_and_safe_filename() -> None:
    catalog = FakeCatalog(
        PackageArchive(
            content=b"raw-skill-zip",
            checksum="sha256:" + "c" * 64,
            version="../1.0",
        )
    )
    writer, delivery = FakeWriter(), FakeDelivery()
    tool = _toolset(catalog=catalog, writer=writer, delivery=delivery)

    result = await tool.call({"source": "skill", "skill_key": "demo"}, call=_call())

    assert catalog.calls == ["demo"]
    assert writer.saved[0]["filename"] == "demo-.._1.0.zip"
    assert delivery.artifacts[0].artifact_id == str(UUID(int=9))
    assert '"source": "skill"' in result.content


@pytest.mark.asyncio
async def test_unknown_arguments_are_rejected() -> None:
    tool = _toolset(catalog=FakeCatalog(PackageArchive(content=b"zip", checksum="sha256:x")))

    with pytest.raises(ToolError) as caught:
        await tool.call({"source": "skill", "skill_key": "demo", "format": "json"}, call=_call())

    assert caught.value.code == "COMMON_VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_missing_skill_is_not_effective() -> None:
    tool = _toolset(catalog=FakeCatalog(None))

    with pytest.raises(ToolError) as caught:
        await tool.call({"source": "skill", "skill_key": "missing"}, call=_call())

    assert caught.value.code == "SKILL_NOT_EFFECTIVE"


@pytest.mark.asyncio
async def test_draft_package_uses_archive_revision() -> None:
    drafts = FakeDrafts(DraftArchive(content=b"draft-zip", revision=4, filename="draft-1-r4.zip"))
    writer = FakeWriter()
    tool = _toolset(drafts=drafts, writer=writer)

    result = await tool.call({"source": "draft", "draft_id": "draft-1"}, call=_call())

    assert drafts.calls[0]["draft_id"] == "draft-1"
    assert writer.saved[0]["filename"] == "draft-1-r4.zip"
    assert '"revision": 4' in result.content


@pytest.mark.asyncio
async def test_draft_requires_exactly_one_identity() -> None:
    tool = _toolset(drafts=FakeDrafts(DraftArchive(content=b"x", revision=1)))

    with pytest.raises(ToolError):
        await tool.call({"source": "draft"}, call=_call())
    with pytest.raises(ToolError):
        await tool.call({"source": "draft", "draft_id": "a", "key": "b"}, call=_call())


@pytest.mark.asyncio
async def test_missing_draft_is_not_found() -> None:
    tool = _toolset(drafts=FakeDrafts(None))

    with pytest.raises(ToolError) as caught:
        await tool.call({"source": "draft", "key": "draft-key"}, call=_call())

    assert caught.value.code == "COMMON_NOT_FOUND"


@pytest.mark.asyncio
async def test_skill_package_reuses_same_artifact() -> None:
    writer = FakeWriter(existing=UUID(int=10))
    delivery = FakeDelivery()
    tool = _toolset(
        catalog=FakeCatalog(PackageArchive(content=b"zip", checksum="sha256:" + "d" * 64)),
        writer=writer,
        delivery=delivery,
    )

    result = await tool.call({"source": "skill", "skill_key": "demo"}, call=_call())

    assert writer.saved == []
    assert delivery.artifacts[0].artifact_id == str(UUID(int=10))
    assert '"deduplicated": true' in result.content


@pytest.mark.asyncio
async def test_draft_degraded_delivery_has_no_link() -> None:
    tool = _toolset(
        drafts=FakeDrafts(DraftArchive(content=b"zip", revision=1)),
        delivery=FakeDelivery(DeliveryOutcome.DEGRADED),
    )

    result = await tool.call({"source": "draft", "key": "demo"}, call=_call())

    assert '"delivery": "FAILED"' in result.content
    assert "https://" not in result.content


def test_skill_package_tool_registers_without_skill_gate() -> None:
    registry = ToolRegistry()
    register_skill_package_export_tool(
        registry,
        tenant_id="tenant",
        catalog=FakeCatalog(None),  # type: ignore[arg-type]
        drafts=FakeDrafts(None),  # type: ignore[arg-type]
        writer=FakeWriter(),  # type: ignore[arg-type]
        delivery=FakeDelivery(),  # type: ignore[arg-type]
    )
    assert [item.name for item in registry.list()] == [EXPORT_SKILL_PACKAGE_TOOL]
