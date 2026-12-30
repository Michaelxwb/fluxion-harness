from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import pytest
from muad_agent_core.tools import ArtifactRef, ToolCall, ToolError, ToolRegistry
from muad_agent_tools.ports import (
    DeliveryOutcome,
    DeliveryReceipt,
    DraftArchive,
    PackageArchive,
    PortError,
    RegisteredArtifact,
)
from muad_agent_tools.runtime.exports import (
    EXPORT_SKILL_PACKAGE_TOOL,
    SkillPackageExportTool,
    register_skill_package_export_tool,
)

DRAFT_ID = str(UUID(int=21))


def _call(**arguments: object) -> ToolCall:
    return ToolCall(call_id="call-1", name=EXPORT_SKILL_PACKAGE_TOOL, arguments=arguments)


class FakeCatalog:
    def __init__(self, package: PackageArchive | None) -> None:
        self.package = package
        self.calls: list[str] = []

    def artifact_id(self, skill_key: str) -> str | None:
        return self.package.artifact_id if self.package else None

    async def raw_package(self, skill_key: str) -> PackageArchive | None:
        self.calls.append(skill_key)
        return self.package


class FakeDrafts:
    def __init__(self, archive: DraftArchive | None) -> None:
        self.archive_value = archive
        self.calls: list[dict[str, object]] = []

    async def archive(
        self, *, draft_id: str | None = None, key: str | None = None,
        if_none_match: str | None = None,
    ) -> DraftArchive:
        self.calls.append({"draft_id": draft_id, "key": key, "if_none_match": if_none_match})
        if self.archive_value is None:
            raise PortError("COMMON_NOT_FOUND", "draft unavailable")
        if self.archive_value.etag == if_none_match:
            return replace(self.archive_value, content=None)
        return self.archive_value


class FakeWriter:
    def __init__(self, *, existing: UUID | None = None) -> None:
        self.existing_id = existing
        self.saved: list[dict[str, object]] = []
        self.records: dict[tuple[object, object], RegisteredArtifact] = {}

    async def find(
        self, *, relative_path: str, source: str
    ) -> RegisteredArtifact | None:
        if self.existing_id is None:
            return self.records.get((relative_path, source))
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
        record = RegisteredArtifact(
            ref=ArtifactRef(
                artifact_id=str(UUID(int=9)),
                media_type=media_type,
                filename=filename,
                checksum="sha256:" + "b" * 64,
                size=len(data),
            ),
            metadata=dict(metadata),  # type: ignore[arg-type]
        )
        self.records[record.metadata["relative_path"], record.metadata["source"]] = record
        return record


class FakeDelivery:
    resource = "delivery:test"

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
            artifact_id="skill-artifact-1",
        )
    )
    writer, delivery = FakeWriter(), FakeDelivery()
    tool = _toolset(catalog=catalog, writer=writer, delivery=delivery)

    result = await tool.call({"source": "skill", "skill_key": "demo"}, call=_call())

    assert catalog.calls == ["demo"]
    assert writer.saved[0]["filename"] == "demo-.._1.0.zip"
    assert writer.saved[0]["metadata"]["relative_path"] == "exports/skill/skill-artifact-1.zip"
    assert delivery.artifacts[0].artifact_id == str(UUID(int=9))
    assert '"source": "skill"' in result.content


@pytest.mark.asyncio
async def test_unknown_arguments_are_rejected() -> None:
    tool = _toolset(
        catalog=FakeCatalog(
            PackageArchive(
                content=b"zip", checksum="sha256:x", artifact_id="skill-artifact-1"
            )
        )
    )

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
    drafts = FakeDrafts(
        DraftArchive(
            content=b"draft-zip",
            revision=4,
            draft_id=DRAFT_ID,
            key="demo",
            etag="r4",
        )
    )
    writer = FakeWriter()
    tool = _toolset(drafts=drafts, writer=writer)

    result = await tool.call({"source": "draft", "draft_id": DRAFT_ID}, call=_call())

    assert drafts.calls[0]["draft_id"] == DRAFT_ID
    assert writer.saved[0]["filename"] == f"draft-{DRAFT_ID}-r4.zip"
    assert writer.saved[0]["metadata"]["relative_path"] == f"exports/draft/{DRAFT_ID}-r4.zip"
    assert writer.saved[0]["metadata"]["draft_id"] == DRAFT_ID
    assert '"revision": 4' in result.content


@pytest.mark.asyncio
async def test_draft_requires_exactly_one_identity() -> None:
    tool = _toolset(
        drafts=FakeDrafts(
            DraftArchive(
                content=b"x", revision=1, draft_id=DRAFT_ID, key="demo", etag="r1"
            )
        )
    )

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
    catalog = FakeCatalog(
        PackageArchive(
            content=b"zip", checksum="sha256:" + "d" * 64, artifact_id="skill-artifact-1",
        )
    )
    tool = _toolset(catalog=catalog, writer=writer, delivery=delivery)

    result = await tool.call({"source": "skill", "skill_key": "demo"}, call=_call())

    assert catalog.calls == []
    assert writer.saved == []
    assert delivery.artifacts[0].artifact_id == str(UUID(int=10))
    assert '"deduplicated": true' in result.content


@pytest.mark.asyncio
async def test_same_draft_revision_uses_one_logical_path_for_id_and_key() -> None:
    writer = FakeWriter()
    drafts = FakeDrafts(
        DraftArchive(content=b"draft-zip", revision=4, draft_id=DRAFT_ID, key="demo", etag="r4")
    )
    tool = _toolset(drafts=drafts, writer=writer)

    first = await tool.call({"source": "draft", "draft_id": DRAFT_ID}, call=_call())
    second = await tool.call({"source": "draft", "key": "demo"}, call=_call())

    assert [item["metadata"]["relative_path"] for item in writer.saved] == [
        f"exports/draft/{DRAFT_ID}-r4.zip"
    ]
    assert drafts.calls[1]["if_none_match"] == "r4"
    assert '"deduplicated": true' in second.content
    assert '"deduplicated": false' in first.content
    assert drafts.archive_value is not None
    drafts.archive_value = replace(drafts.archive_value, revision=5, etag="r5", content=b"new")
    await tool.call({"source": "draft", "key": "demo"}, call=_call())
    assert [item["data"] for item in writer.saved] == [b"draft-zip", b"new"]


@pytest.mark.asyncio
async def test_skill_version_uses_artifact_identity_not_display_key() -> None:
    class VersionedCatalog:
        def __init__(self) -> None:
            self.packages = {
                "demo": PackageArchive(
                    content=b"v1", checksum="sha256:" + "1" * 64,
                    artifact_id="artifact-v1", version="1.0.0",
                ),
                "demo-renamed": PackageArchive(
                    content=b"v2", checksum="sha256:" + "2" * 64,
                    artifact_id="artifact-v2", version="2.0.0",
                ),
            }

        def artifact_id(self, skill_key: str) -> str | None:
            package = self.packages.get(skill_key)
            return package.artifact_id if package else None

        async def raw_package(self, skill_key: str) -> PackageArchive | None:
            return self.packages.get(skill_key)

    writer = FakeWriter()
    tool = _toolset(catalog=VersionedCatalog(), writer=writer)  # type: ignore[arg-type]

    await tool.call({"source": "skill", "skill_key": "demo"}, call=_call())
    await tool.call({"source": "skill", "skill_key": "demo-renamed"}, call=_call())

    paths = [item["metadata"]["relative_path"] for item in writer.saved]
    assert paths == [
        "exports/skill/artifact-v1.zip",
        "exports/skill/artifact-v2.zip",
    ]


@pytest.mark.asyncio
async def test_draft_degraded_delivery_has_no_link() -> None:
    tool = _toolset(
        drafts=FakeDrafts(DraftArchive(content=b"zip", revision=1, draft_id=DRAFT_ID, key="demo", etag="r1")),
        delivery=FakeDelivery(DeliveryOutcome.DEGRADED),
    )

    result = await tool.call({"source": "draft", "key": "demo"}, call=_call())

    assert '"delivery": "FAILED"' in result.content
    assert "https://" not in result.content
    assert result.outcome is not None
    assert result.outcome.error_code == "DELIVERY_FAILED"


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
