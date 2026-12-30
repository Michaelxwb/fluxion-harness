"""Runtime-only execution-record export tool.

The tool is registered only when the Run snapshot contains the
``execution-export`` instruction skill.  It produces one artifact and delegates
delivery to the host's existing artifact pipeline; it never returns a Console
link or a fallback URL.
"""

from __future__ import annotations

import asyncio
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
from muad_agent_core.tools.outcome import (
    tool_exception_outcome,
    unconfirmed_delivery_outcome,
)
from muad_contracts import SkillSource
from muad_contracts.resolve import EXECUTION_EXPORT_SKILL_KEY as EXECUTION_EXPORT_SKILL_KEY
from muad_contracts.tool_runtime import ToolRetrySafety

from ..ports import (
    ArtifactWritePort,
    ConsoleExportPort,
    DeliveryOutcome,
    DeliveryPort,
    DeliveryReceipt,
    DraftArchive,
    DraftPort,
    ExecutionLookupPort,
    ExportArtifactSource,
    PortError,
    RegisteredArtifact,
    SkillCatalogPort,
    TerminalRunOutcome,
)

EXPORT_EXECUTION_RECORD_TOOL = "export_execution_record"
EXPORT_SKILL_PACKAGE_TOOL = "export_skill_package"

_FORMATS = frozenset({"zip", "json"})
_OUTCOMES = frozenset({"any", "failed", "completed", "cancelled"})
_ALLOWED_ARGUMENTS = frozenset({"kind", "execution_id", "outcome", "format"})


def execution_export_enabled(skills: Sequence[object]) -> bool:
    """Only the administrator-managed execution-export Skill opens this capability.

    A user-owned draft with a colliding key must never inherit tenant-wide execution
    export authority. Console resolves the ADMIN Skill only through an explicit grant.
    """
    return any(
        getattr(skill, "key", None) == EXECUTION_EXPORT_SKILL_KEY
        and getattr(skill, "source", None) == SkillSource.ADMIN
        for skill in skills
    )


def _invalid(message: str) -> ToolError:
    return ToolError("COMMON_VALIDATION_ERROR", message)


def _code_of(exc: BaseException, fallback: str) -> str:
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and code else fallback


def _delivery_payload(receipt: DeliveryReceipt) -> tuple[str, str]:
    if receipt.outcome is DeliveryOutcome.DEGRADED:
        return "FAILED", "channel does not support direct file delivery"
    return receipt.outcome.value, receipt.text


def _delivery_result(
    payload: Mapping[str, object], receipt: DeliveryReceipt, delivery_detail: str,
) -> ToolResult:
    body = json.dumps(payload, ensure_ascii=False)
    if receipt.outcome is DeliveryOutcome.UNCONFIRMED:
        return ToolResult(body, outcome=unconfirmed_delivery_outcome())
    if receipt.outcome in {DeliveryOutcome.FAILED, DeliveryOutcome.DEGRADED}:
        return ToolResult(
            body,
            outcome=tool_exception_outcome(
                code="DELIVERY_FAILED",
                message=delivery_detail,
                retryable=False,
                sent=receipt.outcome is DeliveryOutcome.DEGRADED,
            ),
        )
    return ToolResult(body)


def _safe_component(value: str, *, fallback: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", value.strip())
    return safe or fallback


def _int_field(metadata: Mapping[str, object], key: str) -> int | None:
    value = metadata.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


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
        user_text: str = "",
        restore_submission_id: uuid.UUID | None = None,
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
        self._user_text = user_text
        self._restore_submission_id = restore_submission_id
        self._target_lock = asyncio.Lock()
        self._target_required = False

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
            write_targets=static_write_targets(self._delivery.resource),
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

        if kind == "run":
            execution_id = await self._run_target(execution_id, outcome)
        assert execution_id is not None
        return await self._export(kind, execution_id, store_format)

    async def _run_target(self, execution_id: uuid.UUID | None, outcome: TerminalRunOutcome) -> uuid.UUID:
        # Keep the miss across model retries and takeovers until the next user submission.
        async with self._target_lock:
            if self._restore_submission_id is not None:
                self._target_required = await self._lookup.prior_target_miss(
                    tenant_id=self._tenant_id, conversation_id=self._conversation_id,
                    run_id=self._current_run_id, submission_id=self._restore_submission_id,
                )
                self._restore_submission_id = None
            if execution_id is not None:
                if not self._target_required or re.search(
                    rf"(?<![0-9a-f])(?:{execution_id}|{execution_id.hex})(?![0-9a-f])", self._user_text, re.I,
                ):
                    return execution_id
            elif not self._target_required:
                found = await self._lookup.latest_terminal_run(
                    tenant_id=self._tenant_id, conversation_id=self._conversation_id,
                    exclude_run_id=self._current_run_id, outcome=outcome,
                )
                if found is not None:
                    return found
                self._target_required = True
            raise ToolError(
                "EXPORT_TARGET_REQUIRED",
                "no matching terminal Run in this conversation; ask the user for a Run ID "
                "or confirmation to change the filter. Do not select a different record.",
            )

    async def _export(self, kind: str, execution_id: uuid.UUID, store_format: str) -> ToolResult:
        relative_path = f"exports/{kind}/{execution_id}.{store_format}"
        existing = await self._writer.find(
            relative_path=relative_path, source=ExportArtifactSource.EXECUTION
        )
        if existing is not None:
            return await self._deliver(existing, deduplicated=True)

        try:
            exported = (
                await self._console.export_run(
                    tenant_id=self._tenant_id, run_id=execution_id,
                    store_format=store_format,
                    locale=self._locale,
                    trace_id=self._trace_id,
                )
                if kind == "run"
                else await self._console.export_task(
                    tenant_id=self._tenant_id, task_id=execution_id,
                    store_format=store_format,
                    locale=self._locale,
                    trace_id=self._trace_id,
                )
            )
        except Exception as exc:  # noqa: BLE001 - host/Console errors become typed tool errors
            raise ToolError(_code_of(exc, "EXPORT_FAILED"), str(exc)) from exc

        metadata: dict[str, object] = {
            "relative_path": relative_path,
            "source": ExportArtifactSource.EXECUTION,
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
        return _delivery_result(payload, receipt, delivery_detail)


def _draft_selector(arguments: Mapping[str, Any]) -> tuple[str | None, str | None]:
    if "skill_key" in arguments:
        raise _invalid("skill_key is not valid for source=draft")
    draft_id, key = arguments.get("draft_id"), arguments.get("key")
    if (draft_id is None) == (key is None):
        raise _invalid("exactly one of draft_id or key is required for source=draft")
    if draft_id is not None:
        if not isinstance(draft_id, str) or not draft_id.strip():
            raise _invalid("draft_id must be a non-empty string")
        try:
            return str(uuid.UUID(draft_id.strip())), None
        except ValueError as exc:
            raise _invalid("draft_id must be a valid UUID") from exc
    if not isinstance(key, str) or not key.strip():
        raise _invalid("key must be a non-empty string")
    return None, key.strip()


def _draft_path(archive: DraftArchive) -> str:
    return f"exports/draft/{archive.draft_id}-r{archive.revision}.zip"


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
        self._draft_etags: dict[tuple[str, str], str] = {}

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
            write_targets=static_write_targets(self._delivery.resource),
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
        try:
            if source == "skill":
                return await self._export_skill(arguments)
            return await self._export_draft(arguments)
        except PortError as exc:
            raise ToolError(exc.code, exc.message) from exc

    async def _export_skill(self, arguments: Mapping[str, Any]) -> ToolResult:
        skill_key = arguments.get("skill_key")
        if not isinstance(skill_key, str) or not skill_key.strip():
            raise _invalid("skill_key is required for source=skill")
        for forbidden in ("draft_id", "key"):
            if forbidden in arguments:
                raise _invalid(f"{forbidden} is not valid for source=skill")
        skill_key = skill_key.strip()
        artifact_id = self._catalog.artifact_id(skill_key)
        if artifact_id is None:
            raise ToolError("SKILL_NOT_EFFECTIVE", f"skill is not effective: {skill_key}")
        relative_path = f"exports/skill/{artifact_id}.zip"
        existing = await self._writer.find(relative_path=relative_path, source=ExportArtifactSource.SKILL)
        if existing is not None:
            return await self._deliver(existing, deduplicated=True)

        package = await self._catalog.raw_package(skill_key)
        if package is None:
            raise ToolError("SKILL_NOT_EFFECTIVE", f"skill is not effective: {skill_key}")
        safe_key = _safe_component(skill_key, fallback="skill")
        safe_version = _safe_component(package.version, fallback=artifact_id)
        record = await self._save_package(
            package.content,
            filename=package.filename or f"{safe_key}-{safe_version}.zip",
            media_type=package.media_type,
            metadata={
                "relative_path": relative_path,
                "source": ExportArtifactSource.SKILL,
                "skill_key": skill_key,
                "skill_artifact_id": artifact_id,
                "version": package.version,
            },
        )
        return await self._deliver(record, deduplicated=False)

    async def _export_draft(self, arguments: Mapping[str, Any]) -> ToolResult:
        draft_id, key = _draft_selector(arguments)
        selector = ("id", draft_id) if draft_id is not None else ("key", str(key))
        archive = await self._drafts.archive(
            draft_id=draft_id, key=key, if_none_match=self._draft_etags.get(selector)
        )
        existing = await self._writer.find(
            relative_path=_draft_path(archive), source=ExportArtifactSource.DRAFT
        )
        if existing is not None:
            self._remember_draft(archive)
            return await self._deliver(existing, deduplicated=True)

        if archive.content is None:
            archive = await self._drafts.archive(draft_id=draft_id, key=key)
            if archive.content is None:
                raise ToolError("DRAFT_ARCHIVE_UNAVAILABLE", "draft archive body is missing")

        record = await self._save_package(
            archive.content,
            filename=f"draft-{archive.draft_id}-r{archive.revision}.zip",
            media_type="application/zip",
            metadata={
                "relative_path": _draft_path(archive),
                "source": ExportArtifactSource.DRAFT,
                "draft_id": archive.draft_id,
                "key": archive.key,
                "revision": archive.revision,
            },
        )
        self._remember_draft(archive)
        return await self._deliver(record, deduplicated=False)

    def _remember_draft(self, archive: DraftArchive) -> None:
        self._draft_etags[("id", archive.draft_id)] = archive.etag
        self._draft_etags[("key", archive.key)] = archive.etag

    async def _save_package(
        self, content: bytes, *, filename: str, media_type: str, metadata: Mapping[str, object],
    ) -> RegisteredArtifact:
        try:
            return await self._writer.save(
                content, filename=filename, media_type=media_type, kind="DOCUMENT", metadata=metadata
            )
        except Exception as exc:  # noqa: BLE001
            raise ToolError(_code_of(exc, "EXPORT_FAILED"), str(exc)) from exc

    async def _deliver(
        self, record: RegisteredArtifact, *, deduplicated: bool
    ) -> ToolResult:
        receipt = await self._delivery.deliver_registered(record.ref)
        delivery, delivery_detail = _delivery_payload(receipt)
        metadata = record.metadata
        payload_source = (
            "skill" if _text_field(metadata, "source") == ExportArtifactSource.SKILL else "draft"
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
        return _delivery_result(payload, receipt, delivery_detail)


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
    user_text: str = "",
    restore_submission_id: uuid.UUID | None = None,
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
        user_text=user_text,
        restore_submission_id=restore_submission_id,
        trace_id=trace_id,
    ).register(registry)
    return True
