import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from muad_agent_core.tools import (
    ToolCall,
    ToolCapability,
    ToolDefinition,
    ToolEffect,
    ToolError,
    ToolRegistry,
    ToolResult,
    static_write_targets,
)
from muad_contracts import SkillSource
from muad_contracts.attachments import XLSX_MEDIA_TYPE
from muad_contracts.resolve import USAGE_EXPORT_SKILL_KEY
from muad_contracts.tool_runtime import ToolRetrySafety

from ..ports import ArtifactWritePort, DeliveryPort, ExportArtifactSource, PortError
from .exports import _delivery_payload, _delivery_result


class UsageExportPort(Protocol):
    async def export_usage(
        self, *, tenant_id: str, start: str, end: str, timezone: str, trace_id: str,
    ) -> bytes: ...


@dataclass(frozen=True)
class UsageExportTool:
    tenant_id: str
    trace_id: str
    console: UsageExportPort
    writer: ArtifactWritePort
    delivery: DeliveryPort

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="export_usage_data",
            description="Export Fluxion usage as one Excel (.xlsx) attachment with multiple worksheets. "
                        "Use YYYY-MM-DD for inclusive calendar dates or ISO 8601 with a "
                        "time for exact bounds (end exclusive).",
            input_schema={
                "type": "object",
                "required": ["start", "end"],
                "additionalProperties": False,
                "properties": {
                    "start": {"type": "string", "minLength": 10, "maxLength": 40},
                    "end": {"type": "string", "minLength": 10, "maxLength": 40},
                    "timezone": {"type": "string", "maxLength": 64},
                },
            },
            effect=ToolEffect.WRITE,
            retry_safety=ToolRetrySafety.IDEMPOTENT,
            write_targets=static_write_targets("artifact"),
            handler=self.call,
            capabilities=frozenset({ToolCapability.ATTACHMENT_WRITE}),
            externalizable_result=False,
        )

    async def call(self, arguments: Mapping[str, object], *, call: ToolCall) -> ToolResult:
        start, end, zone = arguments.get("start"), arguments.get("end"), arguments.get("timezone", "")
        if not isinstance(start, str) or not isinstance(end, str) or not isinstance(zone, str):
            raise ToolError("COMMON_VALIDATION_ERROR", "Provide valid start and end dates or times.")
        path = "exports/usage/" + json.dumps([start, end, zone, "xlsx"], ensure_ascii=True)
        source = ExportArtifactSource.USAGE
        record = await self.writer.find(relative_path=path, source=source)
        if record is None:
            try:
                content = await self.console.export_usage(
                    tenant_id=self.tenant_id, start=start, end=end, timezone=zone,
                    trace_id=self.trace_id,
                )
            except PortError as exc:
                raise ToolError(exc.code, str(exc)) from exc
            record = await self.writer.save(
                content, filename=f"fluxion-usage-{start[:10]}--{end[:10]}.xlsx",
                media_type=XLSX_MEDIA_TYPE, kind="DOCUMENT",
                metadata={"relative_path": path, "source": source},
            )
        receipt = await self.delivery.deliver_registered(record.ref)
        delivery, detail = _delivery_payload(receipt)
        return _delivery_result(
            {"filename": record.ref.filename, "artifact_id": record.ref.artifact_id,
             "delivery": delivery, "start": start, "end": end},
            receipt, detail,
        )


def register_usage_export_tool(
    registry: ToolRegistry, skills: Sequence[object], tool: UsageExportTool,
) -> None:
    if any(
        getattr(skill, "key", None) == USAGE_EXPORT_SKILL_KEY
        and getattr(skill, "source", None) == SkillSource.ADMIN
        for skill in skills
    ):
        registry.register(tool.definition())
