"""Runtime-only execution-record export tool.

The tool is registered only when the Run snapshot contains the
``execution-export`` instruction skill.  It produces one artifact and delegates
delivery to the host's existing artifact pipeline; it never returns a Console
link or a fallback URL.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from muad_agent_core.tools import (
    ArtifactRef,
    ToolCall,
    ToolCapability,
    ToolConcurrency,
    ToolDefinition,
    ToolEffect,
    ToolError,
    ToolRegistry,
    ToolResult,
    static_write_targets,
)
from muad_agent_core.tools.outcome import BusinessStatus, ExecutionOutcome, FailureControl
from muad_contracts.tool_runtime import ToolRetrySafety

from ..ports import (
    ArtifactWritePort,
    ConsoleExportPort,
    DeliveryOutcome,
    DeliveryPort,
    ExecutionLookupPort,
    TerminalRunOutcome,
)

EXECUTION_EXPORT_SKILL_KEY = "execution-export"
EXPORT_EXECUTION_RECORD_TOOL = "export_execution_record"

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


def _unconfirmed_outcome() -> ExecutionOutcome:
    return ExecutionOutcome(
        business_status=BusinessStatus.NOT_APPLICABLE,
        control=FailureControl(sent=True, outcome_known=False),
    )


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
    ) -> None:
        self._tenant_id = tenant_id
        self._conversation_id = conversation_id
        self._current_run_id = current_run_id
        self._locale = locale
        self._console = console
        self._lookup = lookup
        self._writer = writer
        self._delivery = delivery

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=EXPORT_EXECUTION_RECORD_TOOL,
            description=(
                "Export one Run or one background Task execution record as a zip/json file "
                "and send it to the current conversation. Use kind=run and omit execution_id "
                "for the current conversation's latest terminal Run; pass outcome=failed when "
                "the user asks for the failed one. Task export requires a task execution id. "
                "Never send a Console link; this tool delivers the file itself. If the result "
                "says truncated=true or complete=false, tell the user what is incomplete. If "
                "delivery=UNCONFIRMED, tell the user to check before asking again."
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
            concurrency=ToolConcurrency.SERIAL,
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
        try:
            exported = (
                await self._console.export_run(
                    tenant_id=self._tenant_id,
                    run_id=execution_id,
                    store_format=store_format,
                    locale=self._locale,
                    trace_id="",
                )
                if kind == "run"
                else await self._console.export_task(
                    tenant_id=self._tenant_id,
                    task_id=execution_id,
                    store_format=store_format,
                    locale=self._locale,
                    trace_id="",
                )
            )
        except Exception as exc:  # noqa: BLE001 - host/Console errors become typed tool errors
            raise ToolError(_code_of(exc, "EXPORT_FAILED"), str(exc)) from exc

        relative_path = f"exports/{kind}/{execution_id}.{store_format}"
        checksum = "sha256:" + hashlib.sha256(exported.content).hexdigest()
        existing = await self._writer.find_registered(
            relative_path=relative_path,
            checksum=checksum,
        )
        deduplicated = existing is not None
        if existing is not None:
            artifact = ArtifactRef(
                artifact_id=str(existing),
                media_type=exported.media_type,
                filename=exported.filename,
                checksum=checksum,
                size=len(exported.content),
            )
        else:
            try:
                artifact = await self._writer.save(
                    exported.content,
                    filename=exported.filename,
                    media_type=exported.media_type,
                    kind="DOCUMENT",
                    metadata={
                        "relative_path": relative_path,
                        "source": "execution-export",
                        "target_kind": kind,
                        "target_id": str(execution_id),
                        "format": store_format,
                        "truncated": exported.truncated,
                        "complete": exported.complete,
                        "event_count": exported.event_count,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                raise ToolError(_code_of(exc, "EXPORT_FAILED"), str(exc)) from exc

        receipt = await self._delivery.deliver_registered(artifact)
        delivery = {
            DeliveryOutcome.DELIVERED: "DELIVERED",
            DeliveryOutcome.UNCONFIRMED: "UNCONFIRMED",
            DeliveryOutcome.FAILED: "FAILED",
            DeliveryOutcome.DEGRADED: "FAILED",
        }[receipt.outcome]
        delivery_detail = (
            "channel does not support direct file delivery"
            if receipt.outcome is DeliveryOutcome.DEGRADED
            else receipt.text
        )
        payload = {
            "artifact_id": artifact.artifact_id,
            "filename": exported.filename,
            "size": len(exported.content),
            "format": store_format,
            "truncated": exported.truncated,
            "complete": exported.complete,
            "event_count": exported.event_count,
            "deduplicated": deduplicated,
            "delivery": delivery,
            "delivery_detail": delivery_detail,
        }
        outcome_value = _unconfirmed_outcome() if delivery == "UNCONFIRMED" else None
        return ToolResult(
            json.dumps(payload, ensure_ascii=False),
            **({"outcome": outcome_value} if outcome_value is not None else {}),
        )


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
    ).register(registry)
    return True
