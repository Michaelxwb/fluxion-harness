"""Runtime-only execution-record export tool.

The tool is registered only when the Run snapshot contains the
``execution-export`` instruction skill.  It produces one artifact and delegates
delivery to the host's existing artifact pipeline; it never returns a Console
link or a fallback URL.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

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
from muad_agent_core.tools.outcome import unconfirmed_delivery_outcome
from muad_contracts.tool_runtime import ToolRetrySafety

from ..ports import (
    ArtifactWritePort,
    ConsoleExportPort,
    DeliveryOutcome,
    DeliveryPort,
    DraftPort,
    ExecutionLookupPort,
    PortError,
    RegisteredArtifact,
    SkillCatalogPort,
    TerminalRunOutcome,
)

EXECUTION_EXPORT_SKILL_KEY = "execution-export"
EXPORT_EXECUTION_RECORD_TOOL = "export_execution_record"
EXPORT_SKILL_PACKAGE_TOOL = "export_skill_package"

_FORMATS = frozenset({"zip", "json"})
_OUTCOMES = frozenset({"any", "failed", "completed", "cancelled"})
_ALLOWED_ARGUMENTS = frozenset({"kind", "execution_id", "outcome", "format"})


def execution_export_enabled(skills: Sequence[object]) -> bool:
    return any(getattr(skill, "key", None) == EXECUTION_EXPORT_SKILL_KEY for skill in skills)


def _invalid(message: str) -> ToolError:
    return ToolError("COMMON_VALIDATION_ERROR", message)


def _code_of(exc: BaseException, fallback: str) -> str:
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and code else fallback


def _delivery_payload(receipt: Any) -> tuple[str, str]:
    delivery = {
        DeliveryOutcome.DELIVERED: "DELIVERED",
        DeliveryOutcome.UNCONFIRMED: "UNCONFIRMED",
        DeliveryOutcome.FAILED: "FAILED",
        DeliveryOutcome.DEGRADED: "FAILED",
    }[receipt.outcome]
    detail = (
        "channel does not support direct file delivery"
        if receipt.outcome is DeliveryOutcome.DEGRADED
        else receipt.text
    )
    return delivery, detail


def _safe_component(value: str, *, fallback: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", value.strip())
    return safe or fallback


def _int_field(metadata: Mapping[str, object], key: str) -> int:
    value = metadata.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _text_field(metadata: Mapping[str, object], key: str) -> str:
    value = metadata.get(key)
    return value if isinstance(value, str) else ""


class ExecutionExportTool:
    def __init__(
        self,
        *,
        tenant_id: str,
        conversation_id: uuid.UUID,
        current_run_id: uuid.UUID,
        locale: str,
        console: ConsoleExportPort,
        lookup: ExecutionLookupPort,
        writer: ArtifactWritePort,
        delivery: DeliveryPort,
        trace_id: str = "",
    ) -> None:
        self._tenant_id = tenant_id
        self._conversation_id = conversation_id
        self._current_run_id = current_run_id
        self._locale = locale
        self._console = console
        self._lookup = lookup
        self._writer = writer
        self._delivery = delivery
        self._trace_id = trace_id

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=EXPORT_EXECUTION_RECORD_TOOL,
            description=(
                "Export one Run or one background Task execution record as a zip/json file "
                "and send it to the current conversation. Use kind=run and omit execution_id "
                "for the current conversation's latest terminal Run; pass outcome=failed when "
                "the user asks for the failed one. Task export requires a task execution id "
                "and resolves it within the current tenant; when the user already supplied "
                "that id, call this tool directly instead of pre-checking with get_task. "
                "Pass outcome only when execution_id is omitted. Never send a Console link; "
                "this tool delivers the file itself. If the result says truncated=true or "
                "complete=false, tell the user what is incomplete. If delivery=UNCONFIRMED, "
                "tell the user to check before asking again."
            ),
            input_schema={
                "type": "object",
                "required": ["kind"],
                "additionalProperties": False,
                "properties": {
                    "kind": {"type": "string", "enum": ["run", "task"]},
                    "execution_id": {"type": "string", "minLength": 1},
                    "outcome": {
                        "type": "string",
                        "enum": ["any", "failed", "completed", "cancelled"],
                    },
                    "format": {"type": "string", "enum": ["zip", "json"]},
                },
            },
            effect=ToolEffect.WRITE,
            retry_safety=ToolRetrySafety.IDEMPOTENT,
            write_targets=static_write_targets("artifact"),
            handler=self.call,
            capabilities=frozenset({ToolCapability.ATTACHMENT_WRITE}),
            externalizable_result=False,
        )

    def register(self, registry: ToolRegistry) -> None:
        registry.register(self.definition())

    async def call(self, arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        unknown = set(arguments) - _ALLOWED_ARGUMENTS
        if unknown:
            raise _invalid(f"unsupported arguments: {', '.join(sorted(unknown))}")
        kind = arguments.get("kind")
        if kind not in {"run", "task"}:
            raise _invalid("kind must be run or task")
        raw_id = arguments.get("execution_id")
        execution_id: uuid.UUID | None = None
        if raw_id is not None:
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise _invalid("execution_id must be a non-empty UUID string")
            try:
                execution_id = uuid.UUID(raw_id.strip())
            except ValueError as exc:
                raise _invalid("execution_id must be a valid UUID") from exc
        if kind == "task" and execution_id is None:
            raise _invalid("task export requires execution_id (task execution id)")
        if kind == "task" and "outcome" in arguments:
            raise _invalid("outcome is only valid for kind=run without execution_id")
        if kind == "run" and execution_id is not None and "outcome" in arguments:
            raise _invalid("outcome is only valid when execution_id is omitted")
        raw_outcome = arguments.get("outcome", "any")
        if not isinstance(raw_outcome, str) or raw_outcome not in _OUTCOMES:
            raise _invalid("outcome must be any, failed, completed or cancelled")
        outcome: TerminalRunOutcome = raw_outcome  # type: ignore[assignment]
        store_format = arguments.get("format", "zip")
        if not isinstance(store_format, str) or store_format.lower() not in _FORMATS:
            raise _invalid("format must be zip or json")
        store_format = store_format.lower()

        if kind == "run" and execution_id is None:
            execution_id = await self._lookup.latest_terminal_run(
                tenant_id=self._tenant_id,
                conversation_id=self._conversation_id,
                exclude_run_id=self._current_run_id,
                outcome=outcome,
            )
            if execution_id is None:
                raise ToolError(
                    "EXPORT_TARGET_REQUIRED",
                    "no matching terminal Run in this conversation; provide a Run ID",
                )

        assert execution_id is not None
        relative_path = f"exports/{kind}/{execution_id}.{store_format}"
        existing = await self._writer.find(
            relative_path=relative_path, source="execution-export"
        )
        if existing is not None:
            return await self._deliver(existing, deduplicated=True)

        try:
            exported = (
                await self._console.export_run(
                    tenant_id=self._tenant_id,
                    run_id=execution_id,
                    store_format=store_format,
                    locale=self._locale,
                    trace_id=self._trace_id,
                )
                if kind == "run"
                else await self._console.export_task(
                    tenant_id=self._tenant_id,
                    task_id=execution_id,
                    store_format=store_format,
                    locale=self._locale,
                    trace_id=self._trace_id,
                )
            )
        except Exception as exc:  # noqa: BLE001 - host/Console errors become typed tool errors
            raise ToolError(_code_of(exc, "EXPORT_FAILED"), str(exc)) from exc

        metadata: dict[str, object] = {
            "relative_path": relative_path,
            "source": "execution-export",
            "target_kind": kind,
            "target_id": str(execution_id),
            "format": store_format,
            "truncated": exported.truncated,
            "complete": exported.complete,
            "event_count": exported.event_count,
            "omitted_events": exported.omitted_events,
            "total_events": exported.total_events,
        }
        try:
            record = await self._writer.save(
                exported.content,
                filename=exported.filename,
                media_type=exported.media_type,
                kind="DOCUMENT",
                metadata=metadata,
            )
        except Exception as exc:  # noqa: BLE001
            raise ToolError(_code_of(exc, "EXPORT_FAILED"), str(exc)) from exc
        return await self._deliver(record, deduplicated=False)

    async def _deliver(
        self, record: RegisteredArtifact, *, deduplicated: bool
    ) -> ToolResult:
        receipt = await self._delivery.deliver_registered(record.ref)
        delivery, delivery_detail = _delivery_payload(receipt)
        metadata = record.metadata
        payload = {
            "artifact_id": record.ref.artifact_id,
            "filename": record.ref.filename or _text_field(metadata, "filename"),
            "size": record.ref.size,
            "format": _text_field(metadata, "format") or "zip",
            "truncated": bool(metadata.get("truncated", False)),
            "complete": bool(metadata.get("complete", True)),
            "event_count": _int_field(metadata, "event_count"),
            "omitted_events": _int_field(metadata, "omitted_events"),
            "total_events": _int_field(metadata, "total_events"),
            "deduplicated": deduplicated,
            "delivery": delivery,
            "delivery_detail": delivery_detail,
        }
        body = json.dumps(payload, ensure_ascii=False)
        if delivery == "UNCONFIRMED":
            return ToolResult(body, outcome=unconfirmed_delivery_outcome())
        return ToolResult(body)


class SkillPackageExportTool:
    def __init__(
        self,
        *,
        tenant_id: str,
        catalog: SkillCatalogPort,
        drafts: DraftPort,
        writer: ArtifactWritePort,
        delivery: DeliveryPort,
    ) -> None:
        self._tenant_id = tenant_id
        self._catalog = catalog
        self._drafts = drafts
        self._writer = writer
        self._delivery = delivery

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=EXPORT_SKILL_PACKAGE_TOOL,
            description=(
                "Export one Skill package or one of the current user's drafts as a zip file "
                "to this conversation. source=skill uses the current Run's effective Skill "
                "snapshot; source=draft uses the current tenant + user + agent draft. "
                "Use this tool for binary packages; read_skill_resource is text-only and "
                "will corrupt a zip. Never send a Console link."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "source": {"type": "string", "enum": ["skill", "draft"]},
                    "skill_key": {"type": "string", "minLength": 1},
                    "draft_id": {"type": "string", "minLength": 1},
                    "key": {"type": "string", "minLength": 1},
                },
            },
            effect=ToolEffect.WRITE,
            retry_safety=ToolRetrySafety.IDEMPOTENT,
            write_targets=static_write_targets("artifact"),
            handler=self.call,
            capabilities=frozenset({ToolCapability.ATTACHMENT_WRITE}),
            externalizable_result=False,
        )

    def register(self, registry: ToolRegistry) -> None:
        registry.register(self.definition())

    async def call(self, arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
        unknown = set(arguments) - {"source", "skill_key", "draft_id", "key"}
        if unknown:
            raise _invalid(f"unsupported arguments: {', '.join(sorted(unknown))}")
        source = arguments.get("source", "skill")
        if source not in {"skill", "draft"}:
            raise _invalid("source must be skill or draft")
        if source == "skill":
            skill_key = arguments.get("skill_key")
            if not isinstance(skill_key, str) or not skill_key.strip():
                raise _invalid("skill_key is required for source=skill")
            for forbidden in ("draft_id", "key"):
                if forbidden in arguments:
                    raise _invalid(f"{forbidden} is not valid for source=skill")
            skill_key = skill_key.strip()
            safe_key = _safe_component(skill_key, fallback="skill")
            relative_path = f"exports/skill/{safe_key}.zip"
            existing = await self._writer.find(
                relative_path=relative_path, source="skill-export"
            )
            if existing is not None:
                return await self._deliver(existing, deduplicated=True)
            try:
                package = await self._catalog.raw_package(skill_key)
            except PortError as exc:
                raise ToolError(exc.code, exc.message) from exc
            if package is None:
                raise ToolError("SKILL_NOT_EFFECTIVE", f"skill is not effective: {skill_key}")
            safe_version = _safe_component(package.version, fallback="skill")
            filename = package.filename or f"{safe_key}-{safe_version}.zip"
            metadata: dict[str, object] = {
                "relative_path": relative_path,
                "source": "skill-export",
                "skill_key": skill_key,
                "version": package.version,
            }
            content = package.content
            media_type = package.media_type
        else:
            draft_id = arguments.get("draft_id")
            key = arguments.get("key")
            if "skill_key" in arguments:
                raise _invalid("skill_key is not valid for source=draft")
            if draft_id is not None and (
                not isinstance(draft_id, str) or not draft_id.strip()
            ):
                raise _invalid("draft_id must be a non-empty string")
            if key is not None and (not isinstance(key, str) or not key.strip()):
                raise _invalid("key must be a non-empty string")
            if (draft_id is None) == (key is None):
                raise _invalid("exactly one of draft_id or key is required for source=draft")
            try:
                archive = await self._drafts.archive(
                    draft_id=draft_id if isinstance(draft_id, str) else None,
                    key=key if isinstance(key, str) else None,
                )
            except PortError as exc:
                raise ToolError(exc.code, exc.message) from exc
            if archive is None:
                raise ToolError("COMMON_NOT_FOUND", "draft archive was not found")
            fallback = str(draft_id or key)
            safe_draft = _safe_component(fallback, fallback="draft")
            relative_path = f"exports/draft/{safe_draft}-r{archive.revision}.zip"
            existing = await self._writer.find(
                relative_path=relative_path, source="draft-export"
            )
            if existing is not None:
                return await self._deliver(existing, deduplicated=True)
            filename = archive.filename or f"draft-{safe_draft}-r{archive.revision}.zip"
            metadata = {
                "relative_path": relative_path,
                "source": "draft-export",
                "draft_id": draft_id,
                "key": key,
                "revision": archive.revision,
            }
            content = archive.content
            media_type = "application/zip"

        try:
            record = await self._writer.save(
                content,
                filename=filename,
                media_type=media_type,
                kind="DOCUMENT",
                metadata=metadata,
            )
        except Exception as exc:  # noqa: BLE001
            raise ToolError(_code_of(exc, "EXPORT_FAILED"), str(exc)) from exc
        return await self._deliver(record, deduplicated=False)

    async def _deliver(
        self, record: RegisteredArtifact, *, deduplicated: bool
    ) -> ToolResult:
        receipt = await self._delivery.deliver_registered(record.ref)
        delivery, delivery_detail = _delivery_payload(receipt)
        metadata = record.metadata
        payload_source = (
            "skill" if _text_field(metadata, "source") == "skill-export" else "draft"
        )
        payload = {
            "artifact_id": record.ref.artifact_id,
            "filename": record.ref.filename or _text_field(metadata, "filename"),
            "size": record.ref.size,
            "source": payload_source,
            "deduplicated": deduplicated,
            "delivery": delivery,
            "delivery_detail": delivery_detail,
        }
        if payload_source == "skill":
            payload["skill_key"] = _text_field(metadata, "skill_key")
            payload["version"] = _text_field(metadata, "version")
        else:
            payload["draft_id"] = _text_field(metadata, "draft_id")
            payload["key"] = _text_field(metadata, "key")
            payload["revision"] = _int_field(metadata, "revision")
        body = json.dumps(payload, ensure_ascii=False)
        if delivery == "UNCONFIRMED":
            return ToolResult(body, outcome=unconfirmed_delivery_outcome())
        return ToolResult(body)


def register_skill_package_export_tool(
    registry: ToolRegistry,
    *,
    tenant_id: str,
    catalog: SkillCatalogPort,
    drafts: DraftPort,
    writer: ArtifactWritePort,
    delivery: DeliveryPort,
) -> None:
    SkillPackageExportTool(
        tenant_id=tenant_id,
        catalog=catalog,
        drafts=drafts,
        writer=writer,
        delivery=delivery,
    ).register(registry)


def register_execution_export_tool(
    registry: ToolRegistry,
    *,
    skills: Sequence[object],
    tenant_id: str,
    conversation_id: uuid.UUID,
    current_run_id: uuid.UUID,
    locale: str,
    console: ConsoleExportPort,
    lookup: ExecutionLookupPort,
    writer: ArtifactWritePort,
    delivery: DeliveryPort,
    trace_id: str = "",
) -> bool:
    if not execution_export_enabled(skills):
        return False
    ExecutionExportTool(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        current_run_id=current_run_id,
        locale=locale,
        console=console,
        lookup=lookup,
        writer=writer,
        delivery=delivery,
        trace_id=trace_id,
    ).register(registry)
    return True
