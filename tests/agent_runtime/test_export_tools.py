from __future__ import annotations

import uuid
from types import SimpleNamespace
from uuid import UUID

import pytest
from muad_agent_core.tools import ArtifactRef, ToolCall, ToolError, ToolRegistry
from muad_agent_tools.ports import (
    ConsoleExportResult,
    DeliveryOutcome,
    DeliveryReceipt,
)
from muad_agent_tools.runtime.exports import (
    EXECUTION_EXPORT_SKILL_KEY,
    ExecutionExportTool,
    execution_export_enabled,
    register_execution_export_tool,
)


def _call(**arguments: object) -> ToolCall:
    return ToolCall(call_id="call-1", name="export_execution_record", arguments=arguments)


class FakeConsole:
    def __init__(self) -> None:
        self.run_calls: list[dict[str, object]] = []
        self.task_calls: list[dict[str, object]] = []

    async def export_run(self, **kwargs: object) -> ConsoleExportResult:
        self.run_calls.append(kwargs)
        return ConsoleExportResult(
            content=b"zip",
            media_type="application/zip",
            filename="run-1-failed.zip",
            truncated=True,
            complete=False,
            event_count=9,
            omitted_events=25,
            total_events=34,
        )

    async def export_task(self, **kwargs: object) -> ConsoleExportResult:
        self.task_calls.append(kwargs)
        return ConsoleExportResult(
            content=b"json",
            media_type="application/json",
            filename="task-1.json",
            truncated=False,
            complete=True,
            event_count=2,
        )


class FakeLookup:
    def __init__(self, found: UUID | None) -> None:
        self.found = found
        self.calls: list[dict[str, object]] = []

    async def latest_terminal_run(self, **kwargs: object) -> UUID | None:
        self.calls.append(kwargs)
        return self.found


class FakeWriter:
    def __init__(self, *, existing: UUID | None = None) -> None:
        self.existing = existing
        self.saved: list[dict[str, object]] = []
        self.find_calls: list[dict[str, object]] = []

    async def find_registered(self, *, relative_path: str, checksum: str) -> UUID | None:
        self.find_calls.append({"relative_path": relative_path, "checksum": checksum})
        return self.existing

    async def save(self, data: bytes, **kwargs: object) -> ArtifactRef:
        self.saved.append({"data": data, **kwargs})
        return ArtifactRef(
            artifact_id=str(UUID(int=7)),
            media_type=str(kwargs["media_type"]),
            filename=str(kwargs["filename"]),
            checksum="sha256:" + "a" * 64,
            size=len(data),
        )

    async def find_or_create(
        self,
        data: bytes,
        *,
        filename: str,
        media_type: str,
        kind: str,
        metadata: object,
        relative_path: str,
        checksum: str,
    ) -> tuple[ArtifactRef, bool]:
        existing = await self.find_registered(
            relative_path=relative_path,
            checksum=checksum,
        )
        if existing is not None:
            return (
                ArtifactRef(
                    artifact_id=str(existing),
                    media_type=media_type,
                    filename=filename,
                    checksum=checksum,
                    size=len(data),
                ),
                True,
            )
        return (
            await self.save(
                data,
                filename=filename,
                media_type=media_type,
                kind=kind,
                metadata=metadata,
            ),
            False,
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
            text="failed detail" if self.outcome is DeliveryOutcome.FAILED else "ok",
            fallback_url="https://example.invalid/x" if self.outcome is DeliveryOutcome.DEGRADED else None,
        )


def _toolset(
    *,
    console: FakeConsole | None = None,
    lookup: FakeLookup | None = None,
    writer: FakeWriter | None = None,
    delivery: FakeDelivery | None = None,
) -> ExecutionExportTool:
    return ExecutionExportTool(
        tenant_id="tenant",
        conversation_id=UUID(int=1),
        current_run_id=UUID(int=2),
        locale="zh-CN",
        console=console or FakeConsole(),  # type: ignore[arg-type]
        lookup=lookup or FakeLookup(UUID(int=3)),  # type: ignore[arg-type]
        writer=writer or FakeWriter(),  # type: ignore[arg-type]
        delivery=delivery or FakeDelivery(),  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_default_run_exports_and_delivers_one_artifact() -> None:
    console, lookup, writer, delivery = FakeConsole(), FakeLookup(UUID(int=3)), FakeWriter(), FakeDelivery()
    tool = _toolset(console=console, lookup=lookup, writer=writer, delivery=delivery)

    result = await tool.call({"kind": "run"}, call=_call())

    assert lookup.calls[0]["outcome"] == "any"
    assert console.run_calls[0]["run_id"] == UUID(int=3)
    assert writer.saved[0]["filename"] == "run-1-failed.zip"
    assert delivery.artifacts[0].artifact_id == str(UUID(int=7))
    assert '"deduplicated": false' in result.content
    assert '"truncated": true' in result.content
    assert '"complete": false' in result.content
    assert '"omitted_events": 25' in result.content
    assert '"total_events": 34' in result.content


@pytest.mark.asyncio
async def test_task_requires_execution_id() -> None:
    tool = _toolset()

    with pytest.raises(ToolError) as caught:
        await tool.call({"kind": "task"}, call=_call())

    assert caught.value.code == "COMMON_VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_outcome_failed_filters_lookup() -> None:
    console, lookup = FakeConsole(), FakeLookup(UUID(int=4))
    tool = _toolset(console=console, lookup=lookup)

    await tool.call({"kind": "run", "outcome": "failed"}, call=_call())

    assert lookup.calls[0]["outcome"] == "failed"


@pytest.mark.asyncio
async def test_missing_default_run_returns_target_required() -> None:
    tool = _toolset(lookup=FakeLookup(None))

    with pytest.raises(ToolError) as caught:
        await tool.call({"kind": "run"}, call=_call())

    assert caught.value.code == "EXPORT_TARGET_REQUIRED"


@pytest.mark.asyncio
async def test_explicit_run_id_skips_lookup() -> None:
    console, lookup = FakeConsole(), FakeLookup(None)
    tool = _toolset(console=console, lookup=lookup)
    run_id = uuid.uuid4()

    await tool.call({"kind": "run", "execution_id": str(run_id)}, call=_call())

    assert lookup.calls == []
    assert console.run_calls[0]["run_id"] == run_id


@pytest.mark.asyncio
async def test_same_run_checksum_reuses_artifact() -> None:
    writer, delivery = FakeWriter(existing=UUID(int=5)), FakeDelivery()
    tool = _toolset(writer=writer, delivery=delivery)

    result = await tool.call({"kind": "run", "execution_id": str(UUID(int=6))}, call=_call())

    assert writer.saved == []
    assert delivery.artifacts[0].artifact_id == str(UUID(int=5))
    assert '"deduplicated": true' in result.content


@pytest.mark.asyncio
async def test_unconfirmed_delivery_is_reported() -> None:
    tool = _toolset(delivery=FakeDelivery(DeliveryOutcome.UNCONFIRMED))

    result = await tool.call({"kind": "run", "execution_id": str(UUID(int=6))}, call=_call())

    assert '"delivery": "UNCONFIRMED"' in result.content
    assert result.outcome.control.outcome_known is False


@pytest.mark.asyncio
async def test_degraded_delivery_fails_without_link() -> None:
    tool = _toolset(delivery=FakeDelivery(DeliveryOutcome.DEGRADED))

    result = await tool.call({"kind": "run", "execution_id": str(UUID(int=6))}, call=_call())

    assert '"delivery": "FAILED"' in result.content
    assert "https://" not in result.content
    assert "does not support direct file" in result.content


@pytest.mark.asyncio
async def test_json_format_is_forwarded() -> None:
    console = FakeConsole()
    tool = _toolset(console=console)

    await tool.call(
        {"kind": "task", "execution_id": str(UUID(int=6)), "format": "json"},
        call=_call(),
    )

    assert console.task_calls[0]["store_format"] == "json"


def test_execution_export_gate_uses_skill_key() -> None:
    assert execution_export_enabled([SimpleNamespace(key=EXECUTION_EXPORT_SKILL_KEY)])
    assert not execution_export_enabled([SimpleNamespace(key="other")])


def test_register_execution_export_tool_is_gated() -> None:
    registry = ToolRegistry()
    common = dict(
        tenant_id="tenant",
        conversation_id=UUID(int=1),
        current_run_id=UUID(int=2),
        locale="zh-CN",
        console=FakeConsole(),  # type: ignore[arg-type]
        lookup=FakeLookup(UUID(int=3)),  # type: ignore[arg-type]
        writer=FakeWriter(),  # type: ignore[arg-type]
        delivery=FakeDelivery(),  # type: ignore[arg-type]
    )

    assert not register_execution_export_tool(registry, skills=[], **common)  # type: ignore[arg-type]
    assert not registry.list()
    assert register_execution_export_tool(
        registry,
        skills=[SimpleNamespace(key=EXECUTION_EXPORT_SKILL_KEY)],
        **common,  # type: ignore[arg-type]
    )
    assert [item.name for item in registry.list()] == ["export_execution_record"]
