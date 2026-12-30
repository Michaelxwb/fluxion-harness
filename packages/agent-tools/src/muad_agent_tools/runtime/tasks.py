"""Runtime 任务及计划工具定义。宿主绑定处理器并按本轮授权选择确认或拒绝。"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from muad_agent_core.tools import (
    ToolCapability,
    ToolConcurrency,
    ToolDefinition,
    ToolEffect,
    ToolHandler,
    static_write_targets,
)

GET_TASK_TOOL = "get_task"
LIST_TASKS_TOOL = "list_tasks"
DRAFT_SCHEDULE_TOOL = "draft_schedule"
DRAFT_SCHEDULE_UPDATE_TOOL = "draft_schedule_update"
LIST_DELIVERY_TARGETS_TOOL = "list_delivery_targets"
PROMOTE_RUN_TOOL = "promote_run"
LIST_SCHEDULES_TOOL = "list_schedules"
GET_SCHEDULE_TOOL = "get_schedule"
PAUSE_SCHEDULE_TOOL = "pause_schedule"
RESUME_SCHEDULE_TOOL = "resume_schedule"
CANCEL_SCHEDULE_TOOL = "cancel_schedule"
DELETE_SCHEDULE_TOOL = "delete_schedule"
CANCEL_TASK_TOOL = "cancel_task"
ANSWER_TASK_TOOL = "answer_task"
CONFIRM_SCHEDULE_DRAFT_TOOL = "confirm_schedule_draft"
REJECT_SCHEDULE_DRAFT_TOOL = "reject_schedule_draft"

_TASK_CAPABILITIES = frozenset({ToolCapability.TASK_QUERY})
_TASK_WRITES = static_write_targets("task")

_STRING: Mapping[str, object] = {"type": "string"}
_OBJECT: Mapping[str, object] = {"type": "object"}
_PAGE: Mapping[str, object] = {"type": "integer", "minimum": 1}
_RECURRENCE: Mapping[str, object] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["CRON", "ONCE"]},
        "cron": {**_STRING, "description": "5-field cron, interpreted in the schedule timezone"},
        "run_at": {**_STRING, "description": "ISO8601 with offset (ONCE only)"},
    },
    "required": ["kind"],
    "additionalProperties": False,
}
_PAYLOAD_KIND = {
    "type": "string",
    "enum": ["REMINDER", "SKILL_PLAN", "AGENT_TURN"],
    "description": (
        "Optional. When omitted, the platform derives it from the fields present. Never ask "
        "the user to choose a kind."
    ),
}
_PAYLOAD: Mapping[str, object] = {
    "type": "object",
    "description": (
        "SKILL_PLAN: follow load_skill manifest.invocation_contract over examples. "
        "argv: omit input. stdin: omit argv."
    ),
    "properties": {
        "kind": _PAYLOAD_KIND,
        # REMINDER
        "text": {**_STRING, "description": "REMINDER only: the fixed text to deliver."},
        # SKILL_PLAN：input 只走 stdin，argv 追加到脚本。
        "skill_key": {**_STRING, "description": "Effective Skill key for this run."},
        "skill_id": {**_STRING, "description": "SKILL_PLAN only: skill UUID when already known."},
        "input": {
            "type": "object",
            "description": "stdin only: use declared JSON keys.",
        },
        "argv": {
            "type": "array",
            "items": _STRING,
            "description": (
                "argv only: separate declared --options and values. "
                "For a rolling previous date use {{previous_day}}."
            ),
        },
        "window": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["DAY"]},
                "offset": {"type": "integer", "minimum": -31, "maximum": 31},
            },
            "additionalProperties": False,
        },
        # AGENT_TURN
        "prompt": {
            **_STRING,
            "description": (
                "AGENT_TURN only: the complete, self-contained business prompt. Carry every "
                "constraint the user stated in this conversation (columns, filters, file name, "
                "working-day rules); nobody can answer questions during a scheduled run, so "
                "state the expected deliverable. Preserve the business interval and timezone, "
                "derive epoch milliseconds at execution, never hand-write timestamps. "
                "The host delivers registered outputs. Do not prescribe deliver_artifact or a chat route."
            ),
        },
        "model_ref": {**_STRING, "description": "AGENT_TURN only: optional model reference."},
        "tools_allow": {
            "type": "array",
            "items": _STRING,
            "description": (
                "AGENT_TURN only: tool policy such as SKILL:<skill_key>:<tool>, "
                "MCP:<server>:<tool>, PLATFORM:current_time. Empty means follow the owner."
            ),
        },
        "budget_ref": {
            **_STRING,
            "description": "AGENT_TURN only: budget source; the platform is the only source.",
        },
    },
    "required": [],
    "additionalProperties": False,
}
_DRAFT_ARGS: Mapping[str, object] = {
    "instruction": {
        **_STRING,
        "description": "The user's original request, verbatim (max 4000 chars).",
    },
    "payload": _PAYLOAD,
    "session_target": {
        **_STRING,
        "description": (
            "Context target: isolated (default), current (creator conversation tail), "
            "session:<id> (persistent session) or main. Delivery is a separate choice."
        ),
    },
    "delivery": {
        "type": "object",
        "properties": {
            "intent": {"type": "string", "enum": ["NONE", "PUSH"]},
            "target": {
                **_STRING,
                "description": (
                    "PUSH only: a safe target label returned by list_delivery_targets. "
                    "Omit to use the source chat route when it is already an outbound channel."
                ),
            },
        },
        "required": ["intent"],
        "additionalProperties": False,
        "description": (
            "Use NONE without target for no push or task-center-only. Omit on update to keep delivery. "
            "Normally OMIT: the platform derives delivery from "
            "the source conversation and the configured route. Never ask the user to choose "
            "a channel or target. Only set PUSH when the user explicitly asks to send to an "
            "external channel; never expose channel names or target labels in the question."
        ),
    },
    "timezone": {
        **_STRING,
        "description": "IANA time zone confirmed by the user, e.g. Asia/Shanghai. Never guess.",
    },
    "recurrence": _RECURRENCE,
    "workday_only": {
        "type": "boolean",
        "description": (
            "Set true only when the user asks for weekdays/workdays. Non-workdays are skipped "
            "by the platform calendar (weekends and public holidays). On update, omit this field "
            "to keep the current schedule policy."
        ),
    },
    "name": _STRING,
    "context": {
        "type": "object",
        "properties": {"parameters": _OBJECT, "output": _OBJECT},
        "additionalProperties": False,
    },
    "confidence": {
        "type": "number",
        "minimum": 0,
        "maximum": 1,
        "description": (
            "0..1 confidence that this plan matches the business request. The platform asks "
            "one business question instead of drafting when confidence is low."
        ),
    },
    "reason": {
        **_STRING,
        "description": (
            "One sentence in the user's language explaining why this plan matches the "
            "request; shown on the confirmation card."
        ),
    },
}


_PROMOTE_ARGS: Mapping[str, object] = {
    "run_id": {
        **_STRING,
        "description": "The id of a completed Run whose successful skill call is reused.",
    },
    "instruction": {
        **_STRING,
        "description": "The user's original request for turning the run into a schedule.",
    },
    "timezone": _DRAFT_ARGS["timezone"],
    "recurrence": _RECURRENCE,
    "name": _STRING,
    "session_target": _DRAFT_ARGS["session_target"],
    "delivery": _DRAFT_ARGS["delivery"],
    "window": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["DAY"]},
            "offset": {"type": "integer", "minimum": -31, "maximum": 31},
        },
        "additionalProperties": False,
        "description": (
            "Optional data window. Defaults to the bound date: previous_day -> offset -1, "
            "otherwise 0."
        ),
    },
    "reason": _DRAFT_ARGS["reason"],
}


def _schedule_resource_key(arguments: Mapping[str, object]) -> str | None:
    schedule_id = arguments.get("schedule_id")
    return f"schedule:{schedule_id}" if isinstance(schedule_id, str) and schedule_id else None


def _schedule_list_resource_key(arguments: Mapping[str, object]) -> str:
    """按名字/目标定位要读全量列表：锁在「本用户的 Schedule 列表」上避免并发错位。"""
    return "schedules:list"


def _task_definition(
    name: str,
    description: str,
    handler: ToolHandler,
    *,
    effect: ToolEffect,
    properties: Mapping[str, object],
    required: tuple[str, ...] = (),
    resource_key: Callable[[Mapping[str, object]], str | None] | None = None,
) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=description,
        input_schema={
            "type": "object",
            "properties": dict(properties),
            "required": list(required),
            "additionalProperties": False,
        },
        effect=effect,
        handler=handler,
        write_targets=_TASK_WRITES,
        capabilities=_TASK_CAPABILITIES,
        concurrency=ToolConcurrency.PARALLEL_READ if resource_key is not None else ToolConcurrency.SERIAL,
        resource_key=resource_key,
    )


def list_delivery_targets(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        LIST_DELIVERY_TARGETS_TOOL,
        (
            "List the user's safe outbound push targets. Each item has a `display` for "
            "user-facing text and an opaque `label` for the delivery.target argument; never "
            "print `label` or any external identifier. Call it only when the user "
            "explicitly asks to send to an external channel; never call it for ordinary "
            "schedule creation and never invent a target label. Normal tasks omit delivery "
            "and let the platform use the source conversation / configured route."
        ),
        handler,
        effect=ToolEffect.READ,
        properties={},
    )


def draft_schedule(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        DRAFT_SCHEDULE_TOOL,
        (
            "Draft a NEW schedule. For creation, changes and run promotion, Runtime supplies "
            "the preview. Explain only business requirements. Nothing runs or changes until "
            "the user confirms the latest preview in a later turn. Never confirm it yourself. "
            "Choose from the request without exposing internal options. "
            "pure notification -> REMINDER, fixed skill and fixed parameters -> SKILL_PLAN, "
            "runtime judgment, multiple tools or context -> AGENT_TURN. "
            "For unclear intent or missing required values, ask ONE business question. "
            "Never guess or switch to AGENT_TURN to bypass missing values. "
            "Draft once per independent customer or target. Omit timezone for the platform "
            "default. Ask only if the request depends on a different IANA timezone."
        ),
        handler,
        effect=ToolEffect.WRITE,
        properties=_DRAFT_ARGS,
        required=("instruction", "payload", "recurrence"),
    )


def draft_schedule_update(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        DRAFT_SCHEDULE_UPDATE_TOOL,
        (
            f"Draft a CHANGE using {DRAFT_SCHEDULE_TOOL} fields plus schedule_id or query. "
            "Provide the complete new configuration including timezone. Omit delivery to "
            "keep the existing intent and target. The preview shows the diff."
        ),
        handler,
        effect=ToolEffect.WRITE,
        properties={**_DRAFT_ARGS, "schedule_id": _STRING, "query": _STRING},
        required=("instruction", "payload", "timezone", "recurrence"),
    )


def promote_run(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        PROMOTE_RUN_TOOL,
        (
            "Draft a NEW schedule from a completed Run. Reuse the exact skill, stdin input "
            "and argv from its successful execute(target=skill) call, binding dates to "
            "variables such as {{previous_day}}. Never infer parameters from prose or ask "
            "the user to repeat them. Supply the time and original instruction. Omit timezone "
            "for the platform default."
        ),
        handler,
        effect=ToolEffect.WRITE,
        properties=_PROMOTE_ARGS,
        required=("run_id", "instruction", "recurrence"),
    )


def list_schedules(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        LIST_SCHEDULES_TOOL,
        "List the current user's schedules, newest first.",
        handler,
        effect=ToolEffect.READ,
        properties={"status": _STRING, "page": _PAGE},
        resource_key=_schedule_list_resource_key,
    )


def get_schedule(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        GET_SCHEDULE_TOOL,
        (
            "Get one of the user's schedules by schedule_id, or by name/target text. "
            "Ambiguous text returns the candidates instead of guessing."
        ),
        handler,
        effect=ToolEffect.READ,
        properties={"schedule_id": _STRING, "query": _STRING},
        resource_key=_schedule_resource_key,
    )


def pause_schedule(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        PAUSE_SCHEDULE_TOOL,
        "Pause one of the user's schedules: stop future fires, keep running executions.",
        handler,
        effect=ToolEffect.WRITE,
        properties={"schedule_id": _STRING, "query": _STRING, "reason": _STRING},
    )


def resume_schedule(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        RESUME_SCHEDULE_TOOL,
        "Resume a paused schedule from now on; misses during the pause are not replayed.",
        handler,
        effect=ToolEffect.WRITE,
        properties={"schedule_id": _STRING, "query": _STRING, "reason": _STRING},
    )


def cancel_schedule(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        CANCEL_SCHEDULE_TOOL,
        (
            "Cancel one of the user's schedules. scope FUTURE_ONLY (default) keeps running "
            "executions; ALL_ACTIVE also ends them. A finished (ENDED) schedule cannot be "
            "restarted — create a new one instead."
        ),
        handler,
        effect=ToolEffect.WRITE,
        properties={
            "schedule_id": _STRING,
            "query": _STRING,
            "scope": {"type": "string", "enum": ["FUTURE_ONLY", "ALL_ACTIVE"]},
            "reason": _STRING,
        },
    )


def delete_schedule(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        DELETE_SCHEDULE_TOOL,
        (
            "Delete one of the user's schedules in any status. It is a soft delete from "
            "the user's list; Fire/Execution/event history is kept. Use it only when the "
            "user explicitly asks to delete that schedule."
        ),
        handler,
        effect=ToolEffect.WRITE,
        properties={"schedule_id": _STRING, "query": _STRING},
    )


def confirm_schedule_draft(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        CONFIRM_SCHEDULE_DRAFT_TOOL,
        (
            "Apply the scheduled-task draft the user just saw. Only available when the "
            "user's current message is exactly the confirmation word. The server binds "
            "this action to the exact preview and draft hash admitted with that message; "
            "it takes no draft id. Call it once, then tell the user the result using the localized "
            "message and display labels; do not print the schedule ID, draft ID or raw "
            "status codes."
        ),
        handler,
        effect=ToolEffect.WRITE,
        properties={},
    )


def reject_schedule_draft(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        REJECT_SCHEDULE_DRAFT_TOOL,
        (
            "Discard the scheduled-task draft the user just saw. Only available when the "
            "user's current message is exactly the rejection word. The server binds this "
            "action to the exact preview admitted with that message and immediately "
            "invalidates it. It takes no draft id. Call it once, then tell the user the "
            "result using the localized message and display labels; do not print the "
            "schedule ID, draft ID or raw status codes."
        ),
        handler,
        effect=ToolEffect.WRITE,
        properties={},
    )


def _task_resource_key(arguments: Mapping[str, object]) -> str | None:
    task_id = arguments.get("task_id")
    return f"task:{task_id}" if isinstance(task_id, str) and task_id else None


def _task_list_resource_key(arguments: Mapping[str, object]) -> str:
    """任务列表读取锁在「本用户的任务列表」这一资源上（同键串行）。"""
    return "tasks:list"


def get_task(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        GET_TASK_TOOL,
        (
            "Get status and result of one of the user's background tasks. When the user "
            "asks to relay a completed task's result, copy result.text verbatim into your "
            "reply: do not summarize, condense, or paraphrase it unless the user explicitly "
            "asks for a summary. Its output files can be listed with "
            "list_attachments(scope=task, task_id=...)."
        ),
        handler,
        effect=ToolEffect.READ,
        properties={"task_id": _STRING},
        required=("task_id",),
        resource_key=_task_resource_key,
    )


def list_tasks(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        LIST_TASKS_TOOL,
        "List the current user's background tasks, newest first.",
        handler,
        effect=ToolEffect.READ,
        properties={"status": _STRING, "page": _PAGE},
        resource_key=_task_list_resource_key,
    )


def cancel_task(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        CANCEL_TASK_TOOL,
        "Cancel one of the user's background tasks that has not finished yet.",
        handler,
        effect=ToolEffect.WRITE,
        properties={"task_id": _STRING},
        required=("task_id",),
    )


def answer_task(handler: ToolHandler) -> ToolDefinition:
    return _task_definition(
        ANSWER_TASK_TOOL,
        (
            "Answer the human question of a WAITING_HUMAN background task. First call "
            "get_task; pass its task_id and pending_human.interaction_id, plus a response "
            "object that matches pending_human.input_schema. If the schema is empty, use "
            '{"answer": "<free text>"}. The task_id is cross-checked before any task state '
            "changes, so a wrong id is rejected without resuming another task."
        ),
        handler,
        effect=ToolEffect.WRITE,
        properties={
            "interaction_id": _STRING,
            "response": _OBJECT,
            "task_id": _STRING,
        },
        required=("interaction_id", "response", "task_id"),
    )
