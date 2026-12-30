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
    RegisteredArtifact,
)
from muad_agent_tools.runtime.exports import (
    EXECUTION_EXPORT_SKILL_KEY,
    ExecutionExportTool,
    execution_export_enabled,
    register_execution_export_tool,
)
from muad_agent_tools.runtime.usage_export import UsageExportTool, register_usage_export_tool
from muad_contracts import SkillSource
from muad_contracts.attachments import XLSX_MEDIA_TYPE
from muad_contracts.resolve import USAGE_EXPORT_SKILL_KEY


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
            omitted_events=0,
            total_events=2,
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
        self.existing_id = existing
        self.saved: list[dict[str, object]] = []
        self.find_calls: list[dict[str, object]] = []

    async def find(
        self, *, relative_path: str, source: str
    ) -> RegisteredArtifact | None:
        self.find_calls.append({"relative_path": relative_path, "source": source})
        if self.existing_id is None:
            return None
        return RegisteredArtifact(
            ref=ArtifactRef(
                artifact_id=str(self.existing_id),
                media_type="application/zip",
                filename="run-existing.zip",
                checksum="sha256:" + "a" * 64,
                size=6800,
            ),
            metadata={
                "relative_path": relative_path,
                "source": source,
                "format": "zip",
                "truncated": True,
                "complete": False,
                "event_count": 9,
                "omitted_events": 25,
                "total_events": 34,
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
                artifact_id=str(UUID(int=7)),
                media_type=media_type,
                filename=filename,
                checksum="sha256:" + "a" * 64,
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
            text="failed detail" if self.outcome is DeliveryOutcome.FAILED else "ok",
            fallback_url="https://example.invalid/x" if self.outcome is DeliveryOutcome.DEGRADED else None,
        )


def _toolset(
    *,
    console: FakeConsole | None = None,
    lookup: FakeLookup | None = None,
    writer: FakeWriter | None = None,
    delivery: FakeDelivery | None = None,
    trace_id: str = "",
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
        trace_id=trace_id,
    )


def test_tool_description_does_not_ask_the_model_to_precheck_with_get_task() -> None:
    description = _toolset().definition().description
    assert "instead of pre-checking with get_task" in description


@pytest.mark.asyncio
async def test_trace_id_is_forwarded_to_console() -> None:
    console = FakeConsole()
    tool = _toolset(console=console, trace_id="trace-1")

    await tool.call({"kind": "run", "execution_id": str(UUID(int=6))}, call=_call())

    assert console.run_calls[0]["trace_id"] == "trace-1"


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
async def test_run_outcome_with_explicit_id_is_rejected() -> None:
    tool = _toolset()

    with pytest.raises(ToolError) as caught:
        await tool.call(
            {"kind": "run", "execution_id": str(uuid.uuid4()), "outcome": "failed"},
            call=_call(),
        )

    assert caught.value.code == "COMMON_VALIDATION_ERROR"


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
async def test_existing_logical_path_reuses_artifact_without_console_export() -> None:
    console = FakeConsole()
    writer, delivery = FakeWriter(existing=UUID(int=5)), FakeDelivery()
    tool = _toolset(console=console, writer=writer, delivery=delivery)

    result = await tool.call({"kind": "run", "execution_id": str(UUID(int=6))}, call=_call())

    assert console.run_calls == []
    assert writer.find_calls[0]["source"] == "execution-export"
    assert writer.saved == []
    assert delivery.artifacts[0].artifact_id == str(UUID(int=5))
    assert '"deduplicated": true' in result.content
    assert '"omitted_events": 25' in result.content
    assert '"total_events": 34' in result.content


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
    assert result.outcome is not None
    assert result.outcome.error_code == "DELIVERY_FAILED"
    assert result.outcome.business_status.value == "FAILED"


@pytest.mark.asyncio
async def test_json_format_is_forwarded() -> None:
    console = FakeConsole()
    tool = _toolset(console=console)

    await tool.call(
        {"kind": "task", "execution_id": str(UUID(int=6)), "format": "json"},
        call=_call(),
    )

    assert console.task_calls[0]["store_format"] == "json"


def test_execution_export_gate_requires_the_admin_managed_skill() -> None:
    assert execution_export_enabled(
        [SimpleNamespace(key=EXECUTION_EXPORT_SKILL_KEY, source=SkillSource.ADMIN)]
    )
    assert not execution_export_enabled(
        [SimpleNamespace(key=EXECUTION_EXPORT_SKILL_KEY, source=SkillSource.USER)]
    )
    assert not execution_export_enabled(
        [SimpleNamespace(key=EXECUTION_EXPORT_SKILL_KEY, source=SkillSource.SYSTEM)]
    )
    assert not execution_export_enabled([SimpleNamespace(key="other", source=SkillSource.ADMIN)])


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
        skills=[SimpleNamespace(key=EXECUTION_EXPORT_SKILL_KEY, source=SkillSource.ADMIN)],
        **common,  # type: ignore[arg-type]
    )
    assert [item.name for item in registry.list()] == ["export_execution_record"]


async def test_usage_export_tool_is_gated_and_delivers_one_workbook() -> None:
    class UsageConsole:
        async def export_usage(self, **kwargs: object) -> bytes:
            assert kwargs["tenant_id"] == "tenant"
            assert kwargs["start"] == "2026-12-23"
            assert kwargs["end"] == "2026-12-29"
            return b"workbook"

    registry = ToolRegistry()
    writer, delivery = FakeWriter(), FakeDelivery()
    tool = UsageExportTool("tenant", "trace-1", UsageConsole(), writer, delivery)
    for source in (SkillSource.USER, SkillSource.SYSTEM):
        skills = [SimpleNamespace(key=USAGE_EXPORT_SKILL_KEY, source=source)]
        register_usage_export_tool(registry, skills, tool)
        assert not registry.list()

    register_usage_export_tool(
        registry, [SimpleNamespace(key=USAGE_EXPORT_SKILL_KEY, source=SkillSource.ADMIN)], tool,
    )
    assert [item.name for item in registry.list()] == ["export_usage_data"]
    args = {"start": "2026-12-23", "end": "2026-12-29"}
    await tool.call(args, call=ToolCall(call_id="usage-1", name="export_usage_data", arguments=args))
    assert len(writer.saved) == 1
    assert writer.saved[0]["filename"] == "fluxion-usage-2026-12-23--2026-12-29.xlsx"
    assert writer.saved[0]["media_type"] == XLSX_MEDIA_TYPE
