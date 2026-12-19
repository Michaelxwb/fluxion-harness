"""Runtime 内置任务工具（docs/04 §7.5，scheduled-task-v2 design §2.3.5 / §3.2.8）。

**模型侧只有一条写路径：产 Draft。** `draft_schedule` / `draft_schedule_update` 把候选配置交给
Worker 的 Draft API（API-01），模型回执只含业务说明所需的信息；同一
回合 Runtime 再写一条普通助手消息（`message.completed`），聊天流按普通文本展示预览。生效只能
由用户后续回复「确认」触发本回合的受门禁确认工具（API-27）——这里没有 surface 的用户动作来源，
「同轮自确认」在网络协议层不可达（`SCHEDULE_CONFIRMATION_REQUIRED`）。

**查询与生命周期**走已授权的 Worker 生命周期 API。目标用 `schedule_id` 精确定位，或用名字/
目标描述匹配：命中多条一律 `SCHEDULE_AMBIGUOUS` 并回候选，绝不静默挑一个；零命中是
`SCHEDULE_NOT_FOUND`。`ENDED`/`CANCELLED` 的任务不可改也不可恢复——只能新建。

**自然语言时间**由模型经 `current_time` 推算，但时区必须是用户确认过的 IANA 名：缺时区就问
用户（`SCHEDULE_TIMEZONE_REQUIRED`），绝不回退服务端时区。多个客户/独立目标必须各建各的
Schedule：参数里出现多值目标即拒绝并提示拆分（design §2.3.9）。

actor 只取自已认证 Run 上下文（工具参数里没有 actor 字段，无法伪造），Worker 端再按
`X-Actor-User-Id` 校验归属。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from muad_agent_core.failures import failure_hint
from muad_agent_core.tools import (
    ToolCall,
    ToolCapability,
    ToolConcurrency,
    ToolDefinition,
    ToolEffect,
    ToolError,
    ToolHandler,
    ToolRegistry,
    ToolResult,
    static_write_targets,
)
from muad_agent_core.tools.outcome import AgentDisposition, ExecutionOutcome
from muad_api import AppError
from muad_api.activity_messages import ActivityMessages, activity_messages
from muad_api.error_codes import ErrorCode
from muad_contracts import (
    CHANNEL_DISPLAY_KEYS,
    DeliveryRouteInput,
    DraftKind,
    ResolveDefinitionRequest,
    ResolvedSkill,
    SchedulePreview,
    SkillInvocationContract,
    delivery_target_key,
)
from muad_contracts.enums import ScheduleStatus
from muad_contracts.platform_settings import PlatformSettingsError, parse_platform_settings
from muad_contracts.scheduling import ScheduleDestination
from muad_logging import get_logger
from pydantic import ValidationError

from ..infrastructure.db import SessionFactoryProvider
from .ports import PlatformSettingsClient, ResolveClient
from .schedule_authoring import (
    DeliveryTargetOption,
    ScheduleAuthoringContext,
    ScheduleAuthoringError,
    ScheduleAuthoringResult,
    compile_schedule_payload,
    finish_schedule_plan,
)
from .schedule_draft_events import (
    DraftReply,
    ScheduleDraftPreview,
    destination_text,
    publish_schedule_draft_preview,
)
from .schedule_promotion import (
    PromotionError,
    PromotionFacts,
    load_promotion_facts,
    promotion_proposal,
)
from .task_client import (
    TaskSubmissionContext,
    WorkerTaskClient,
    submission_idempotency_key,
)
from .worker_errors import WorkerResponseError, public_message

logger = get_logger(__name__)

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
GET_TASK_TOOL = "get_task"
LIST_TASKS_TOOL = "list_tasks"
CANCEL_TASK_TOOL = "cancel_task"
ANSWER_TASK_TOOL = "answer_task"
CONFIRM_SCHEDULE_DRAFT_TOOL = "confirm_schedule_draft"
REJECT_SCHEDULE_DRAFT_TOOL = "reject_schedule_draft"
DRAFT_STATUS_PENDING = "PENDING"

#: 模型可见状态码 → `activity_messages.fixed` 词条；用户只看到本地化标签。
_DISPLAY_KEYS: Mapping[str, Mapping[str, str]] = {
    "status": {
        "PENDING": "schedule_label_status_pending",
        "CONFIRMED": "schedule_label_status_confirmed",
        "REJECTED": "schedule_label_status_rejected",
        "EXPIRED": "schedule_label_status_expired",
    },
    "schedule_status": {
        "ACTIVE": "schedule_label_schedule_active",
        "PAUSED": "schedule_label_schedule_paused",
        "NEEDS_ATTENTION": "schedule_label_schedule_needs_attention",
        "ENDED": "schedule_label_schedule_ended",
        "CANCELLED": "schedule_label_schedule_cancelled",
    },
}


def _display_text(activity: ActivityMessages, group: str, code: object) -> str:
    """把内部枚举翻译成回复 locale 的标签；未知值不把裸码带回用户正文。"""
    value = str(code or "")
    key = _DISPLAY_KEYS[group].get(value)
    return activity.fixed(key) if key else activity.fixed("schedule_label_unknown")


#: 终态任务：只能新建，不能改时间也不能恢复（design §3.2.10 / E-13）。
TERMINAL_SCHEDULE_STATUSES = frozenset({ScheduleStatus.ENDED.value, ScheduleStatus.CANCELLED.value})

TASK_SUMMARY_KEYS = (
    "task_id",
    "status",
    "task_type_label",
    "skill_execution_mode",
    "trigger_type",
    "schedule_id",
    "schedule_fire_id",
    "wait_kind",
    "cancel_requested",
    "result",
    "error_code",
    "error_message",
    "deadline_at",
    "create_time",
    "finished_at",
)

_STRING: Mapping[str, Any] = {"type": "string"}
_OBJECT: Mapping[str, Any] = {"type": "object"}
_PAGE: Mapping[str, Any] = {"type": "integer", "minimum": 1}
_RECURRENCE: Mapping[str, Any] = {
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
_PAYLOAD: Mapping[str, Any] = {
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
_DRAFT_ARGS: Mapping[str, Any] = {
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


_PROMOTE_ARGS: Mapping[str, Any] = {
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


class TaskToolError(ToolError):
    """工具面的稳定失败：`code` 进模型上下文，`data` 只放可公开的结构化提示。"""

    #: 带结构化字段但属于环境/内部失败：不可纠正，模型重试也不会成功。
    _NON_RETRYABLE_DATA_CODES = frozenset(
        {
            ErrorCode.COMMON_INTERNAL_ERROR.value,
            ErrorCode.PLATFORM_SETTINGS_UNAVAILABLE.value,
        }
    )

    def __init__(
        self,
        code: str,
        message: str,
        data: dict[str, Any] | None = None,
        *,
        retryable: bool | None = None,
        sent: bool = False,
        outcome_known: bool = True,
        diagnostic: Mapping[str, object] | None = None,
        needs_external_action: bool = False,
    ) -> None:
        if retryable is None and data and outcome_known:
            retryable = code not in self._NON_RETRYABLE_DATA_CODES
        super().__init__(
            code,
            message,
            detail=data,
            retryable=retryable,
            sent=sent,
            outcome_known=outcome_known,
            diagnostic=diagnostic,
        )
        self.data = data
        self.needs_external_action = needs_external_action

    def outcome(self) -> ExecutionOutcome:
        outcome = super().outcome()
        if not self.needs_external_action:
            return outcome
        return replace(outcome, control=replace(outcome.control, agent_disposition=AgentDisposition.STOP))


def _invocation_contract(skill: ResolvedSkill | None) -> SkillInvocationContract | None:
    if skill is None:
        return None
    raw = skill.frontmatter.get("invocation_contract")
    if not isinstance(raw, Mapping):
        return None
    try:
        return SkillInvocationContract.model_validate(raw)
    except ValidationError:
        return None


def _schema(properties: Mapping[str, Any], required: Sequence[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": dict(properties),
        "required": list(required),
        "additionalProperties": False,
    }


def _uuid_arg(arguments: Mapping[str, Any], key: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(arguments.get(key)))
    except ValueError as exc:
        raise TaskToolError(ErrorCode.COMMON_VALIDATION_ERROR.value, f"{key} must be a UUID") from exc


def _answer_idempotency_key(context: TaskSubmissionContext, call_id: str) -> str:
    source = str(context.source_run_id) if context.source_run_id else "adhoc"
    return f"answer:{source}:{call_id[:120]}"


def _object_arg(arguments: Mapping[str, Any], key: str) -> dict[str, Any] | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TaskToolError(ErrorCode.COMMON_VALIDATION_ERROR.value, f"{key} must be an object")
    return dict(value)


def _query(arguments: Mapping[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if isinstance(arguments.get("status"), str):
        params["status"] = arguments["status"]
    page = arguments.get("page")
    params["page"] = page if isinstance(page, int) and page >= 1 else 1
    return params


_TASK_TYPE_LABEL_KEYS = {
    "BATCH": "task_type_label_batch",
    "SKILL": "task_type_label_skill",
    "AGENTIC": "task_type_label_agentic",
    "REMINDER": "task_type_label_reminder",
}


def _task_type_label(data: Mapping[str, Any], activity: ActivityMessages) -> str:
    """模型可见任务类型只用本地化标签，不把内部枚举带回正文。"""
    key = _TASK_TYPE_LABEL_KEYS.get(str(data.get("task_type") or ""), "task_type_label_unknown")
    return activity.fixed(key)


def _task_summary(data: Mapping[str, Any], activity: ActivityMessages) -> dict[str, Any]:
    summary = {key: data.get(key) for key in TASK_SUMMARY_KEYS}
    summary["task_type_label"] = _task_type_label(data, activity)
    return summary


def _task_detail(data: Mapping[str, Any], activity: ActivityMessages) -> dict[str, Any]:
    detail = _task_summary(data, activity)
    pending = data.get("pending_human")
    detail["pending_human"] = dict(pending) if isinstance(pending, Mapping) else None
    return detail


Handler = Callable[..., Awaitable[Any]]
ResourceKey = Callable[[Mapping[str, Any]], str | None]
#: name / description / schema / effect / handler / concurrency / resource_key
ToolSpec = tuple[str, str, dict[str, Any], ToolEffect, Handler, ToolConcurrency, ResourceKey | None]


def _task_resource_key(arguments: Mapping[str, Any]) -> str | None:
    task_id = arguments.get("task_id")
    return f"task:{task_id}" if isinstance(task_id, str) and task_id else None


def _schedule_resource_key(arguments: Mapping[str, Any]) -> str | None:
    schedule_id = arguments.get("schedule_id")
    return f"schedule:{schedule_id}" if isinstance(schedule_id, str) and schedule_id else None


def _task_list_resource_key(arguments: Mapping[str, Any]) -> str:
    """任务列表读取锁在「本用户的任务列表」这一资源上（同键串行）。"""
    return "tasks:list"


def _schedule_list_resource_key(arguments: Mapping[str, Any]) -> str:
    """按名字/目标定位要读全量列表：锁在「本用户的 Schedule 列表」上避免并发错位。"""
    return "schedules:list"


def _instruction_arg(arguments: Mapping[str, Any]) -> str:
    value = arguments.get("instruction")
    if not isinstance(value, str) or not value.strip():
        raise TaskToolError(
            ErrorCode.COMMON_VALIDATION_ERROR.value, "instruction is required"
        )
    return value.strip()


def _multi_target_fields(parameters: Mapping[str, Any]) -> list[str]:
    """一个 Draft 只承载一个目标：参数里出现多值列表就是被合并的复合指令（design §2.3.9）。"""
    return sorted(
        str(key)
        for key, value in parameters.items()
        if isinstance(value, (list, tuple)) and len({json.dumps(item, sort_keys=True) for item in value}) > 1
    )


def _context_arg(arguments: Mapping[str, Any]) -> dict[str, Any]:
    raw = _object_arg(arguments, "context") or {}
    parameters = raw.get("parameters")
    if parameters is not None and not isinstance(parameters, Mapping):
        raise TaskToolError(ErrorCode.COMMON_VALIDATION_ERROR.value, "context.parameters must be an object")
    merged: dict[str, Any] = {}
    if isinstance(parameters, Mapping):
        merged = _multi_target_guard(parameters)
    output = raw.get("output")
    if output is not None and not isinstance(output, Mapping):
        raise TaskToolError(ErrorCode.COMMON_VALIDATION_ERROR.value, "context.output must be an object")
    return {"parameters": merged, "output": dict(output) if isinstance(output, Mapping) else {}}


def _multi_target_guard(parameters: Mapping[str, Any]) -> dict[str, Any]:
    collapsed = _multi_target_fields(parameters)
    if collapsed:
        raise TaskToolError(
            ErrorCode.SCHEDULE_DRAFT_INVALID.value,
            "one draft carries exactly one target: split the request and create one schedule "
            "per customer/target, each with a single value for these parameters",
            {"reason": "MULTIPLE_TARGETS", "fields": collapsed},
        )
    return dict(parameters)


def _authoring_context(
    context: TaskSubmissionContext,
    inherit_delivery: bool,
) -> ScheduleAuthoringContext:
    return ScheduleAuthoringContext(
        skills={skill.key: skill for skill in context.skills},
        mcp_servers=context.mcp_servers,
        entry_channel=context.entry_channel,
        delivery_route=context.delivery_route,
        conversation_id=context.conversation_id,
        inherit_delivery=inherit_delivery,
    )


class BackgroundTaskToolSet:
    """注册任务/定时任务工具。`session_factory` 只用于同回合写 Draft 确认卡片事件。"""

    def __init__(
        self,
        *,
        client: WorkerTaskClient,
        context: TaskSubmissionContext,
        skills: Sequence[ResolvedSkill],
        session_factory: SessionFactoryProvider | None = None,
        draft_reply: DraftReply | None = None,
        settings_client: PlatformSettingsClient | None = None,
        fallback_timezone: str | None = None,
        resolve_client: ResolveClient | None = None,
    ) -> None:
        self._client = client
        self._context = context
        self._skills = {skill.key: skill for skill in skills}
        self._session_factory = session_factory
        self._draft_reply = draft_reply
        self._settings_client = settings_client
        self._fallback_timezone = fallback_timezone
        self._resolve_client = resolve_client

    def register(self, registry: ToolRegistry) -> None:
        for definition in self._definitions():
            registry.register(definition)

    def _wrap(self, handler: Handler) -> ToolHandler:
        async def run(arguments: Mapping[str, Any], *, call: ToolCall) -> ToolResult:
            try:
                payload = await handler(arguments, call_id=call.call_id)
            except TaskToolError as exc:
                self._attach_local_owner(exc)
                raise
            except WorkerResponseError as exc:
                data = await self._validated_worker_detail(exc, arguments)
                hint = failure_hint(
                    exc.code, locale=self._context.locale, tool=call.name, detail=data
                )
                raise TaskToolError(
                    exc.code,
                    exc.public_message,
                    data,
                    # A read-only lookup miss is a normal tool failure, not a reason to
                    # hard-stop the run; only action-owning tools need an external owner.
                    needs_external_action=(
                        call.name != GET_TASK_TOOL
                        and (hint.action_owner == "ADMIN" or (not data and exc.retryable is not True))
                    ),
                    retryable=exc.retryable,
                    sent=exc.sent,
                    outcome_known=exc.outcome_known,
                    diagnostic={
                        "detail": data,
                        "cause": hint.title,
                        "next_step": hint.next_step,
                        "action_owner": hint.action_owner,
                        "hint_known": hint.known,
                        "message_source": exc.message_source,
                    },
                ) from exc
            except AppError as exc:
                hint = failure_hint(exc.code, locale=self._context.locale, tool=call.name)
                raise TaskToolError(
                    exc.code,
                    public_message(exc.code, self._context.locale),
                    diagnostic={
                        "detail": {},
                        "cause": hint.title,
                        "next_step": hint.next_step,
                        "action_owner": hint.action_owner,
                        "hint_known": hint.known,
                        "message_source": "CATALOG",
                    },
                ) from exc
            return ToolResult(json.dumps(payload, ensure_ascii=False, default=str))

        return run

    def _attach_local_owner(self, exc: TaskToolError) -> None:
        """Local tool errors keep their in-process text; add the shared grounded facts."""
        hint = failure_hint(exc.code, locale=self._context.locale, detail=exc.detail)
        diagnostic = dict(exc.diagnostic or {})
        diagnostic.update(
            {
                "detail": exc.detail or {},
                "cause": hint.title,
                "next_step": hint.next_step,
                "hint_known": hint.known,
                "message_source": diagnostic.get("message_source") or "LOCAL",
            }
        )
        if hint.action_owner is not None:
            diagnostic["action_owner"] = hint.action_owner
        exc.diagnostic = diagnostic

    async def _validated_worker_detail(
        self, exc: WorkerResponseError, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Keep allowed_values only when the latest frozen Skill contract proves them."""
        detail = dict(exc.data)
        allowed = detail.get("allowed_values")
        if not isinstance(allowed, list) or not allowed:
            return detail
        skill = await self._latest_skill(arguments)
        contract = _invocation_contract(skill)
        expected_channel = (
            "argv" if detail.get("field") == "payload.argv" else "stdin"
        )
        properties = (
            contract.contract_schema.get("properties")
            if contract is not None and contract.invocation == expected_channel
            else None
        )
        if not isinstance(properties, dict):
            detail.pop("allowed_values", None)
            return detail
        accepted: list[str] = []
        for item in allowed:
            if not isinstance(item, str):
                continue
            name = item[2:] if item.startswith("--") else item
            if name in properties:
                accepted.append(item)
        if accepted:
            detail["allowed_values"] = accepted
        else:
            detail.pop("allowed_values", None)
        return detail

    async def _latest_skill(self, arguments: Mapping[str, Any]) -> ResolvedSkill | None:
        if self._resolve_client is None:
            return None
        payload = arguments.get("payload")
        key = payload.get("skill_key") if isinstance(payload, Mapping) else None
        identifier = payload.get("skill_id") if isinstance(payload, Mapping) else None
        if not isinstance(key, str) or not key.strip():
            key = None
        if isinstance(identifier, str) and identifier.strip():
            try:
                skill_id = uuid.UUID(identifier)
            except ValueError:
                skill_id = None
        else:
            skill_id = None
        if key is None and skill_id is None:
            return None
        try:
            resolved = await self._resolve_client.resolve(
                ResolveDefinitionRequest(
                    agent_id=self._context.agent.id,
                    actor_user_id=self._context.actor_user_id,
                ),
                tenant_id=self._context.tenant_id,
                trace_id=self._context.trace_id,
            )
        except Exception as resolve_error:  # noqa: BLE001 - never replace the original tool failure
            logger.warning(
                "latest_skill_contract_unavailable error=%s", type(resolve_error).__name__
            )
            return None
        for skill in resolved.skills:
            if skill_id is not None and skill.skill_id == skill_id:
                return skill
            if key is not None and skill.key == key.strip():
                return skill
        return None

    def _definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(
            ToolDefinition(
                name=name,
                description=description,
                input_schema=schema,
                effect=effect,
                write_targets=static_write_targets("task"),
                handler=self._wrap(handler),
                capabilities=frozenset({ToolCapability.TASK_QUERY}),
                concurrency=concurrency,
                resource_key=resource_key,
            )
            for name, description, schema, effect, handler, concurrency, resource_key in (
                *self._schedule_specs(),
                *self._task_specs(),
            )
        )

    def _schedule_specs(self) -> tuple[ToolSpec, ...]:
        draft_schema = _schema(_DRAFT_ARGS, ("instruction", "payload", "recurrence"))
        update_schema = _schema(
            {**_DRAFT_ARGS, "schedule_id": _STRING, "query": _STRING},
            (
                "instruction",
                "payload",
                "timezone",
                "recurrence",
                "schedule_id|query",
            ),
        )
        update_schema["required"] = ["instruction", "payload", "timezone", "recurrence"]
        specs: list[ToolSpec] = [
            (
                LIST_DELIVERY_TARGETS_TOOL,
                "List the user's safe outbound push targets. Each item has a `display` for "
                "user-facing text and an opaque `label` for the delivery.target argument; never "
                "print `label` or any external identifier. Call it only when the user "
                "explicitly asks to send to an external channel; never call it for ordinary "
                "schedule creation and never invent a target label. Normal tasks omit delivery "
                "and let the platform use the source conversation / configured route.",
                _schema({}, ()),
                ToolEffect.READ,
                self._list_delivery_targets,
                ToolConcurrency.SERIAL,
                None,
            ),
            (
                DRAFT_SCHEDULE_TOOL,
                "Runtime supplies the preview. Explain only the business requirements. "
                "Do not ask for a channel by default. Use NONE to stop push or PUSH to restore it. "
                "Prepare a NEW scheduled task for the user to confirm. It only creates a draft: "
                "nothing runs and nothing is saved until the user confirms the card in the chat. "
                "Decide from the business request, without asking the user to pick internals: "
                "pure notification -> REMINDER; fixed skill and fixed parameters -> SKILL_PLAN; "
                "runtime judgment, multiple tools or context -> AGENT_TURN. If the intent is "
                "ambiguous, ask ONE business question (for example whether the customer/scope "
                "is fixed) instead of guessing or offering an internal option menu. "
                "Use delivery.intent=NONE when asked not to push. Otherwise "
                "normally omit delivery. Call it once per independent customer/target. Omit "
                "timezone to use the platform default; ask only when the user's intent depends "
                "on a different IANA timezone.",
                draft_schema,
                ToolEffect.WRITE,
                self._draft_schedule,
                ToolConcurrency.SERIAL,
                None,
            ),
            (
                DRAFT_SCHEDULE_UPDATE_TOOL,
                "Runtime supplies the preview. Explain only the business requirements. "
                "Do not ask for a channel by default. Use NONE to stop push or PUSH to restore it. "
                "Prepare a CHANGE to one of the user's schedules (same fields as "
                f"{DRAFT_SCHEDULE_TOOL}, plus schedule_id or query to locate it). Repeat the "
                "COMPLETE new configuration except delivery: omit delivery unless changing it. The preview "
                "shows the before/after diff. It only creates a draft — the user must confirm it.",
                update_schema,
                ToolEffect.WRITE,
                self._draft_schedule_update,
                ToolConcurrency.SERIAL,
                None,
            ),
            (
                PROMOTE_RUN_TOOL,
                "Runtime supplies the preview. Explain only the business requirements. "
                "Do not ask for a channel by default. Use NONE to stop push or PUSH to restore it. "
                "Turn one of the user's completed Runs into a NEW scheduled task draft. It reuses "
                "the exact skill, stdin input and argv recorded from a successful "
                "execute(target=skill) call in that run, binds date values to scheduler "
                "variables such as {{previous_day}}, and only creates a draft: nothing runs and "
                "nothing is saved until the user confirms the card. Use this instead of asking "
                "the user to restate parameters. Provide the schedule time and the user's "
                "instruction; omit timezone to use the platform default. Never invent skill "
                "parameters from prose.",
                _schema(_PROMOTE_ARGS, ("run_id", "instruction", "recurrence")),
                ToolEffect.WRITE,
                self._promote_run,
                ToolConcurrency.SERIAL,
                None,
            ),
            (
                LIST_SCHEDULES_TOOL,
                "List the current user's schedules, newest first.",
                _schema({"status": _STRING, "page": _PAGE}, ()),
                ToolEffect.READ,
                self._list_schedules,
                ToolConcurrency.PARALLEL_READ,
                _schedule_list_resource_key,
            ),
            (
                GET_SCHEDULE_TOOL,
                "Get one of the user's schedules by schedule_id, or by name/target text. "
                "Ambiguous text returns the candidates instead of guessing.",
                _schema({"schedule_id": _STRING, "query": _STRING}, ()),
                ToolEffect.READ,
                self._get_schedule,
                ToolConcurrency.PARALLEL_READ,
                _schedule_resource_key,
            ),
            (
                PAUSE_SCHEDULE_TOOL,
                "Pause one of the user's schedules: stop future fires, keep running executions.",
                _schema({"schedule_id": _STRING, "query": _STRING, "reason": _STRING}, ()),
                ToolEffect.WRITE,
                self._pause_schedule,
                ToolConcurrency.SERIAL,
                None,
            ),
            (
                RESUME_SCHEDULE_TOOL,
                "Resume a paused schedule from now on; misses during the pause are not replayed.",
                _schema({"schedule_id": _STRING, "query": _STRING, "reason": _STRING}, ()),
                ToolEffect.WRITE,
                self._resume_schedule,
                ToolConcurrency.SERIAL,
                None,
            ),
            (
                CANCEL_SCHEDULE_TOOL,
                "Cancel one of the user's schedules. scope FUTURE_ONLY (default) keeps running "
                "executions; ALL_ACTIVE also ends them. A finished (ENDED) schedule cannot be "
                "restarted — create a new one instead.",
                _schema(
                    {
                        "schedule_id": _STRING,
                        "query": _STRING,
                        "scope": {"type": "string", "enum": ["FUTURE_ONLY", "ALL_ACTIVE"]},
                        "reason": _STRING,
                    },
                    (),
                ),
                ToolEffect.WRITE,
                self._cancel_schedule,
                ToolConcurrency.SERIAL,
                None,
            ),
            (
                DELETE_SCHEDULE_TOOL,
                "Delete one of the user's schedules in any status. It is a soft delete from "
                "the user's list; Fire/Execution/event history is kept. Use it only when the "
                "user explicitly asks to delete that schedule.",
                _schema({"schedule_id": _STRING, "query": _STRING}, ()),
                ToolEffect.WRITE,
                self._delete_schedule,
                ToolConcurrency.SERIAL,
                None,
            ),
        ]
        authorization = getattr(self._context, "draft_action", None)
        if authorization is not None and authorization.action == "CONFIRM":
            specs.append(
                (
                    CONFIRM_SCHEDULE_DRAFT_TOOL,
                    "Apply the scheduled-task draft the user just saw. Only available when the "
                    "user's current message is exactly the confirmation word. The server binds "
                    "this action to the exact preview and draft hash admitted with that message; "
                    "it takes no draft id. Call it once, then tell the user the result using the localized "
                    "message and display labels; do not print the schedule ID, draft ID or raw "
                    "status codes.",
                    _schema({}, ()),
                    ToolEffect.WRITE,
                    self._confirm_schedule_draft,
                    ToolConcurrency.SERIAL,
                    None,
                )
            )
        if authorization is not None and authorization.action == "REJECT":
            specs.append(
                (
                    REJECT_SCHEDULE_DRAFT_TOOL,
                    "Discard the scheduled-task draft the user just saw. Only available when the "
                    "user's current message is exactly the rejection word. The server binds this "
                    "action to the exact preview admitted with that message and immediately "
                    "invalidates it. It takes no draft id. Call it once, then tell the user the "
                    "result using the localized message and display labels; do not print the "
                    "schedule ID, draft ID or raw status codes.",
                    _schema({}, ()),
                    ToolEffect.WRITE,
                    self._reject_schedule_draft,
                    ToolConcurrency.SERIAL,
                    None,
                )
            )
        return tuple(specs)

    def _task_specs(self) -> tuple[ToolSpec, ...]:
        return (
            (
                GET_TASK_TOOL,
                "Get status and result of one of the user's background tasks. When the user "
                "asks to relay a completed task's result, copy result.text verbatim into your "
                "reply: do not summarize, condense, or paraphrase it unless the user explicitly "
                "asks for a summary. Its output files can be listed with "
                "list_attachments(scope=task, task_id=...).",
                _schema({"task_id": _STRING}, ("task_id",)),
                ToolEffect.READ,
                self._get_task,
                ToolConcurrency.PARALLEL_READ,
                _task_resource_key,
            ),
            (
                LIST_TASKS_TOOL,
                "List the current user's background tasks, newest first.",
                _schema({"status": _STRING, "page": _PAGE}, ()),
                ToolEffect.READ,
                self._list_tasks,
                ToolConcurrency.PARALLEL_READ,
                _task_list_resource_key,
            ),
            (
                CANCEL_TASK_TOOL,
                "Cancel one of the user's background tasks that has not finished yet.",
                _schema({"task_id": _STRING}, ("task_id",)),
                ToolEffect.WRITE,
                self._cancel_task,
                ToolConcurrency.SERIAL,
                None,
            ),
            (
                ANSWER_TASK_TOOL,
                "Answer the human question of a WAITING_HUMAN background task. First call "
                "get_task; pass its task_id and pending_human.interaction_id, plus a response "
                "object that matches pending_human.input_schema. If the schema is empty, use "
                '{"answer": "<free text>"}. The task_id is cross-checked before any task state '
                "changes, so a wrong id is rejected without resuming another task.",
                _schema(
                    {
                        "interaction_id": _STRING,
                        "response": _OBJECT,
                        "task_id": _STRING,
                    },
                    ("interaction_id", "response", "task_id"),
                ),
                ToolEffect.WRITE,
                self._answer_task,
                ToolConcurrency.SERIAL,
                None,
            ),
        )

    # ---------------------------------------------------------------- Draft

    async def _list_delivery_targets(
        self, arguments: Mapping[str, Any], *, call_id: str
    ) -> dict[str, Any]:
        targets = await self._delivery_targets()
        activity = activity_messages(self._context.locale)
        totals: dict[str, int] = {}
        for target in targets:
            totals[target.route.channel] = totals.get(target.route.channel, 0) + 1
        seen: dict[str, int] = {}
        items: list[dict[str, str]] = []
        for target in targets:
            channel = target.route.channel
            seen[channel] = seen.get(channel, 0) + 1
            key = CHANNEL_DISPLAY_KEYS.get(channel, "schedule_target_display_other")
            display = activity.fixed(key)
            if totals[channel] > 1:
                display = f"{display} {seen[channel]}"
            items.append({"label": target.label, "display": display, "channel": channel})
        return {"targets": items}

    async def _draft_schedule(self, arguments: Mapping[str, Any], *, call_id: str) -> dict[str, Any]:
        return await self._draft(arguments, kind=DraftKind.CREATE)

    async def _draft_schedule_update(
        self, arguments: Mapping[str, Any], *, call_id: str
    ) -> dict[str, Any]:
        target = await self._resolve_schedule(arguments, include_detail=True)
        _editable_target(target)
        return await self._draft(arguments, kind=DraftKind.UPDATE, target=target)

    async def _draft(
        self,
        arguments: Mapping[str, Any],
        *,
        kind: DraftKind,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        authoring = await self._authoring(arguments, target=target)
        if authoring.clarification is not None:
            return self._clarification(authoring)
        return await self._submit_draft(arguments, kind=kind, target=target, authoring=authoring)

    async def _promote_run(
        self, arguments: Mapping[str, Any], *, call_id: str
    ) -> dict[str, Any]:
        """S-13：从一次成功运行的真实 skill 调用提升为 Draft（参数不复推）。"""
        if self._session_factory is None:
            raise TaskToolError(
                ErrorCode.COMMON_INTERNAL_ERROR.value,
                "run history is unavailable in this execution context",
            )
        run_id = _uuid_arg(arguments, "run_id")
        try:
            facts = await load_promotion_facts(
                self._session_factory,
                tenant_id=self._context.tenant_id,
                actor_user_id=self._context.actor_user_id,
                agent_id=self._context.agent.id,
                run_id=run_id,
            )
        except PromotionError as exc:
            raise TaskToolError(exc.code, exc.message, exc.data) from exc
        timezone = arguments.get("timezone")
        if not isinstance(timezone, str) or not timezone.strip():
            timezone = await self._default_timezone(arguments)
        if not isinstance(timezone, str) or not timezone.strip():
            raise TaskToolError(
                ErrorCode.SCHEDULE_TIMEZONE_REQUIRED.value,
                "the platform default timezone is unavailable; ask the user for an IANA timezone",
            )
        proposal = promotion_proposal(facts, arguments, timezone=timezone)
        authoring = await self._authoring(proposal.arguments)
        if authoring.clarification is not None:
            return self._clarification(authoring)
        return await self._submit_draft(
            proposal.arguments,
            kind=DraftKind.CREATE,
            target=None,
            authoring=authoring,
            extra={"promotion": self._promotion_payload(proposal.facts)},
        )

    def _promotion_payload(self, facts: PromotionFacts) -> dict[str, Any]:
        """Tool receipt facts: what was copied and which dates were bound."""
        return {
            "skill_key": facts.skill_key,
            "executed_at": facts.executed_at.isoformat(),
            "input": dict(facts.input),
            "argv": list(facts.argv),
            "bindings": dict(facts.bindings),
        }

    async def _submit_draft(
        self,
        arguments: Mapping[str, Any],
        *,
        kind: DraftKind,
        target: Mapping[str, Any] | None,
        authoring: ScheduleAuthoringResult,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Draft 的唯一下游：body → Worker API-01 → 同回合卡片 → 工具回执。"""
        plan = authoring.plan
        assert plan is not None
        body = self._draft_body(arguments, kind=kind, target=target, authoring=authoring)
        response = await self._client.create_schedule_draft(
            tenant_id=self._context.tenant_id,
            agent_id=self._context.agent.id,
            actor_user_id=self._context.actor_user_id,
            entry_channel=self._context.entry_channel,
            draft=body,
            idempotency_key=self._draft_key(body),
            trace_id=self._context.trace_id,
            locale=self._context.locale,
        )
        card = _draft_card(response, kind=kind)
        card = replace(
            card,
            preview=card.preview.model_copy(
                update={
                    "confidence": authoring.confidence,
                    "reason": authoring.reason,
                }
            ),
        )
        seq = await self._publish_preview(card)
        receipt = {
            "resolved_payload": plan.payload.model_dump(
                mode="json", include={"text", "prompt", "input", "argv", "window"}
            ),
            "preview_publication": "PUBLISHED" if seq is not None else "UNPUBLISHED",
            "next_step": (
                self._next_step() if seq is not None
                else "Report preview publication failure. Request a new preview."
            ),
        }
        if extra:
            receipt.update(extra)
        return receipt

    async def _authoring(
        self, arguments: Mapping[str, Any], *, target: Mapping[str, Any] | None = None,
    ) -> ScheduleAuthoringResult:
        delivery = arguments.get("delivery")
        inherit = target is not None and (
            "delivery" not in arguments
            or (delivery == {"intent": "PUSH"} and target.get("delivery_intent") == "PUSH")
        )
        context = _authoring_context(self._context, inherit)
        try:
            body = compile_schedule_payload(arguments, context=context)
            targets = await self._delivery_targets() if context.needs_delivery_targets(delivery) else ()
            return finish_schedule_plan(
                arguments,
                body,
                context=replace(
                    context,
                    delivery_targets=targets,
                    default_timezone=await self._default_timezone(arguments),
                ),
            )
        except ScheduleAuthoringError as exc:
            raise TaskToolError(exc.code, exc.message, exc.data) from exc

    async def _default_timezone(self, arguments: Mapping[str, Any]) -> str | None:
        """Read the current platform timezone only when the caller did not provide one."""
        raw = arguments.get("timezone")
        if isinstance(raw, str) and raw.strip():
            return None
        if self._settings_client is None:
            return self._fallback_timezone
        try:
            snapshot = await self._settings_client.fetch_snapshot(
                tenant_id=self._context.tenant_id
            )
            return parse_platform_settings(snapshot.settings).locale.default_timezone
        except (AppError, PlatformSettingsError) as exc:
            raise TaskToolError(
                ErrorCode.PLATFORM_SETTINGS_UNAVAILABLE.value,
                "platform settings are unavailable; cannot resolve the default timezone",
            ) from exc

    async def _delivery_targets(self) -> tuple[DeliveryTargetOption, ...]:
        """Read the owner's outbound targets; an unavailable list is an empty list, not a guess."""
        try:
            data = await self._client.list_delivery_targets(
                tenant_id=self._context.tenant_id,
                actor_user_id=self._context.actor_user_id,
                agent_id=self._context.agent.id,
                trace_id=self._context.trace_id,
            )
        except AppError:
            logger.warning("schedule_delivery_targets_unavailable")
            return ()
        options: list[DeliveryTargetOption] = []
        items = data.get("items") if isinstance(data, Mapping) else None
        if not isinstance(items, list):
            return ()
        for item in items:
            if not isinstance(item, Mapping):
                continue
            label = item.get("label")
            route = item.get("route")
            if not isinstance(label, str) or not isinstance(route, Mapping):
                continue
            try:
                parsed = DeliveryRouteInput.model_validate(route)
            except ValidationError:
                continue
            options.append(DeliveryTargetOption(label=label, route=parsed))
        return tuple(options)

    def _clarification(self, authoring: ScheduleAuthoringResult) -> dict[str, Any]:
        clarification = authoring.clarification
        assert clarification is not None
        return {
            "status": "NEEDS_CLARIFICATION",
            "needs_clarification": True,
            "confidence": authoring.confidence,
            "reason": authoring.reason,
            "question": clarification.question,
            "fields": list(clarification.fields),
            "next_step": (
                "Ask the user this ONE business question in their language. Do not offer "
                "internal choices, and do not create a draft until the answer is clear."
            ),
        }

    def _next_step(self) -> str:
        return (
            "Explain only the business requirements from the complete task: customer/scope, "
            "deliverables, filters, reporting window, columns and parameters. Runtime supplies "
            "status, schedule time, destination, budget, preflight and confirmation in its own "
            "preview; do not repeat them, even if the user mentioned them. Never print enum codes, "
            "UUIDs, hashes, route IDs, delivery target labels or external user identifiers. "
            "Do not repeat the confirm/reject instruction."
        )

    def _draft_body(
        self,
        arguments: Mapping[str, Any],
        *,
        kind: DraftKind,
        target: Mapping[str, Any] | None,
        authoring: ScheduleAuthoringResult,
    ) -> dict[str, Any]:
        plan = authoring.plan
        assert plan is not None
        context = _context_arg(arguments)
        # 入口只作审计（design §2.3.6）：入口不是数据隔离边界，可见性仍按 user+agent。
        context["source"] = {
            "origin_bot_account_id": (
                str(self._context.entry_id) if self._context.entry_id is not None else None
            ),
            "origin_channel": self._context.entry_channel,
        }
        if (
            plan.session_target.kind in ("current", "main")
            and self._context.conversation_id is not None
        ):
            # current/main 的会话身份来自可信 Run 上下文，不让模型自报。
            context["session_conversation_id"] = str(self._context.conversation_id)
        body: dict[str, Any] = {
            "kind": kind.value,
            "instruction": _instruction_arg(arguments),
            "recurrence": dict(authoring.recurrence or {}),
            "context": context,
            "payload": plan.payload.model_dump(mode="json"),
            "session_target": str(plan.session_target),
        }
        if self._context.delivery_route is not None:
            body["source_target_key"] = delivery_target_key(self._context.delivery_route)
        if "delivery" in plan.model_fields_set:
            body["delivery"] = plan.delivery.model_dump(mode="json", exclude_none=True)
        if kind is DraftKind.UPDATE:
            if target is None:
                raise TaskToolError(ErrorCode.COMMON_VALIDATION_ERROR.value, "update needs a target")
            policy = dict(target.get("policy") or {})
            workday_only = arguments.get("workday_only")
            if workday_only is not None:
                policy["workday_only"] = bool(workday_only)
            body["policy"] = policy
        else:
            workday_only = arguments.get("workday_only")
            body["policy"] = {"workday_only": bool(workday_only) if workday_only is not None else False}
        name = arguments.get("name")
        if isinstance(name, str) and name.strip():
            body["name"] = name.strip()
        if kind is DraftKind.UPDATE:
            if target is None:
                raise TaskToolError(ErrorCode.COMMON_VALIDATION_ERROR.value, "update needs a target")
            body["base_schedule_id"] = target["schedule_id"]
            body["base_config_version"] = target["config_version"]
        return body

    def _draft_key(self, body: Mapping[str, Any]) -> str:
        """同一个 Run 里同配置的 Draft 重试复用同一条（authoring 元数据不属于配置）。"""
        canonical = json.dumps(dict(body), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
        return f"run:{self._context.source_run_id or 'ad-hoc'}:schedule-draft:{digest}"

    async def _publish_preview(self, card: ScheduleDraftPreview) -> int | None:
        """同回合写一条预览助手消息；没有事件 sink 时显式降级并留痕。"""
        context = self._context
        run_id = context.source_run_id
        if self._session_factory is None or run_id is None or context.conversation_id is None:
            logger.warning(
                "schedule_draft_preview_unpublished draft_id=%s reason=no_event_sink",
                card.draft_id,
            )
            return None
        try:
            reply = self._draft_reply
            standalone = reply is not None and reply.standalone
            seq = await publish_schedule_draft_preview(
                self._session_factory,
                tenant_id=context.tenant_id,
                conversation_id=context.conversation_id,
                run_id=run_id,
                card=card,
                message_id=context.input_message_id if standalone else None,
                locale=context.locale,
                route=context.delivery_route,
                agent_id=context.agent.id,
                platform_user_id=context.actor_user_id,
            )
            if reply is not None and standalone:
                reply.published = True
            return seq
        except Exception as exc:  # noqa: BLE001 - 预览写失败不能把已落库的 Draft 报成失败
            logger.warning(
                "schedule_draft_preview_unpublished draft_id=%s error=%s",
                card.draft_id,
                type(exc).__name__,
            )
            return None

    async def _confirm_schedule_draft(
        self, arguments: Mapping[str, Any], *, call_id: str
    ) -> dict[str, Any]:
        return await self._act_on_bound_draft("CONFIRM")

    async def _reject_schedule_draft(
        self, arguments: Mapping[str, Any], *, call_id: str
    ) -> dict[str, Any]:
        return await self._act_on_bound_draft("REJECT")

    async def _act_on_bound_draft(self, action: str) -> dict[str, Any]:
        """只处理受理时绑定的那一条预览；模型不能自报 draft id，也不能回退。"""
        context = self._context
        authorization = context.draft_action
        if authorization is None or authorization.action != action:
            return self._draft_action_blocked("NOT_READY")
        ref = authorization.confirmation_ref
        draft_id = authorization.draft_id
        draft = await self._client.get_schedule_draft(
            tenant_id=context.tenant_id,
            actor_user_id=context.actor_user_id,
            agent_id=context.agent.id,
            draft_id=draft_id,
            trace_id=context.trace_id,
            locale=context.locale,
        )
        status = str(draft.get("status") or "")
        if status != DRAFT_STATUS_PENDING:
            return self._draft_state_result(status, action)
        if not self._draft_is_live(draft):
            return self._draft_state_result("EXPIRED", action)
        if str(draft.get("draft_hash") or "") != authorization.draft_hash:
            return self._draft_action_blocked("STALE")
        entry_channel = context.entry_channel or ""
        if action == "CONFIRM":
            response = await self._client.confirm_schedule_draft(
                tenant_id=context.tenant_id,
                actor_user_id=context.actor_user_id,
                agent_id=context.agent.id,
                draft_id=draft_id,
                draft_hash=authorization.draft_hash,
                entry_channel=entry_channel,
                confirmation_ref=ref,
                trace_id=context.trace_id,
                locale=context.locale,
            )
            preview = draft.get("preview")
            timezone_name = (
                preview.get("timezone") if isinstance(preview, Mapping) else None
            )
            return self._confirmed_result(
                response,
                timezone_name=timezone_name if isinstance(timezone_name, str) else None,
            )
        response = await self._client.reject_schedule_draft(
            tenant_id=context.tenant_id,
            actor_user_id=context.actor_user_id,
            agent_id=context.agent.id,
            draft_id=draft_id,
            entry_channel=entry_channel,
            confirmation_ref=ref,
            trace_id=context.trace_id,
            locale=context.locale,
        )
        return self._rejected_result(response)

    def _draft_is_live(self, draft: Mapping[str, Any]) -> bool:
        expires_at = draft.get("expires_at")
        if not isinstance(expires_at, str):
            raise TaskToolError(
                ErrorCode.COMMON_INTERNAL_ERROR.value, "draft expiry is missing"
            )
        try:
            moment = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise TaskToolError(
                ErrorCode.COMMON_INTERNAL_ERROR.value, "draft expiry is invalid"
            ) from exc
        return moment > datetime.now(UTC)

    def _draft_action_blocked(self, reason: str) -> dict[str, Any]:
        keys = {
            "STALE": "schedule_draft_stale",
            "NOT_READY": "schedule_draft_not_ready",
        }
        key = keys.get(reason, "schedule_draft_not_ready")
        return {
            "status": reason,
            "message": activity_messages(self._context.locale).fixed(key),
        }

    def _draft_state_result(self, status: str, action: str) -> dict[str, Any]:
        activity = activity_messages(self._context.locale)
        if status == "REJECTED" and action == "REJECT":
            # 对已拒绝的预览再拒绝：事实已成立，不需要也不应该重新生成。
            key = "schedule_draft_receipt_rejected"
        else:
            keys = {
                "CONFIRMED": "schedule_draft_state_confirmed",
                "REJECTED": "schedule_draft_state_rejected",
                "EXPIRED": "schedule_draft_state_expired",
            }
            key = keys.get(status, "schedule_draft_state_unavailable")
        return {
            "status": status or "UNAVAILABLE",
            "display": {"status": _display_text(activity, "status", status)},
            "next_step": (
                "Use the localized message. Do not print raw status codes, draft IDs "
                "or the error code."
            ),
            "message": activity.fixed(key),
        }

    def _confirmed_result(
        self,
        response: Mapping[str, Any],
        *,
        timezone_name: str | None,
    ) -> dict[str, Any]:
        activity = activity_messages(self._context.locale)
        next_fire_at = _readable_moment(response.get("next_fire_at"), timezone_name)
        message = (
            activity.fixed("schedule_draft_receipt_confirmed", first_fire_at=next_fire_at)
            if next_fire_at is not None
            else activity.fixed("schedule_draft_receipt_confirmed_no_fire")
        )
        destination = None
        if response.get("destination"):
            target = ScheduleDestination.model_validate(response["destination"])
            destination = destination_text(target, self._context.locale)
            message = "\n".join((str(response["effective_name"]), message, destination))
        return {
            "status": "CONFIRMED",
            "next_fire_at": response.get("next_fire_at"),
            "display": {
                "status": _display_text(activity, "schedule_status", response.get("status")),
                "first_fire_at": next_fire_at,
                "destination": destination,
            },
            "next_step": (
                "Use the localized status and first-run time. Never print the schedule ID, "
                "draft ID or raw status code. Do not repeat the confirm/reject instruction."
            ),
            "message": message,
        }

    def _rejected_result(
        self, response: Mapping[str, Any]
    ) -> dict[str, Any]:
        activity = activity_messages(self._context.locale)
        return {
            "status": "REJECTED",
            "rejected_at": response.get("rejected_at"),
            "display": {"status": _display_text(activity, "status", "REJECTED")},
            "next_step": (
                "Use the localized message. Do not print the draft ID, raw status code "
                "or schedule IDs."
            ),
            "message": activity.fixed("schedule_draft_receipt_rejected"),
        }

    # ------------------------------------------------------------ Lifecycle

    async def _resolve_schedule(
        self, arguments: Mapping[str, Any], *, include_detail: bool = False
    ) -> dict[str, Any]:
        """`schedule_id` 精确定位；否则按名字/目标匹配，多条一律回候选（不猜）。"""
        if isinstance(arguments.get("schedule_id"), str) and arguments["schedule_id"].strip():
            return await self._client.get_schedule(
                tenant_id=self._context.tenant_id,
                schedule_id=_uuid_arg(arguments, "schedule_id"),
                actor_user_id=self._context.actor_user_id,
                trace_id=self._context.trace_id,
            )
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            raise TaskToolError(
                ErrorCode.COMMON_VALIDATION_ERROR.value,
                "provide schedule_id, or query with the schedule's name/target",
            )
        return await self._match_schedule(query.strip(), include_detail=include_detail)

    async def _match_schedule(
        self, query: str, *, include_detail: bool = False
    ) -> dict[str, Any]:
        data = await self._client.list_schedules(
            tenant_id=self._context.tenant_id,
            actor_user_id=self._context.actor_user_id,
            trace_id=self._context.trace_id,
            page=1,
            page_size=100,
        )
        needle = query.casefold()
        matches = [
            dict(item)
            for item in data.get("items") or []
            if isinstance(item, Mapping)
            and needle in str(item.get("name") or "").casefold()
        ]
        if not matches:
            raise TaskToolError(
                ErrorCode.SCHEDULE_NOT_FOUND.value,
                "no schedule of this user matches that name/target",
                {"query": query},
            )
        if len(matches) > 1:
            raise TaskToolError(
                ErrorCode.SCHEDULE_AMBIGUOUS.value,
                "several schedules match; ask the user which one, then call again with its "
                "schedule_id",
                {
                    "query": query,
                    "candidates": [
                        {
                            "schedule_id": item.get("schedule_id"),
                            "name": item.get("name"),
                            "status": item.get("status"),
                            "next_fire_at": item.get("next_fire_at"),
                        }
                        for item in matches
                    ],
                },
            )
        if not include_detail:
            return matches[0]
        return await self._client.get_schedule(
            tenant_id=self._context.tenant_id,
            schedule_id=uuid.UUID(str(matches[0]["schedule_id"])),
            actor_user_id=self._context.actor_user_id,
            trace_id=self._context.trace_id,
        )

    async def _get_schedule(self, arguments: Mapping[str, Any], *, call_id: str) -> dict[str, Any]:
        return await self._resolve_schedule(arguments, include_detail=True)

    async def _pause_schedule(self, arguments: Mapping[str, Any], *, call_id: str) -> dict[str, Any]:
        return await self._lifecycle(arguments, call_id=call_id, action="pause")

    async def _resume_schedule(self, arguments: Mapping[str, Any], *, call_id: str) -> dict[str, Any]:
        target = await self._resolve_schedule(arguments)
        _editable_target(target)
        return await self._lifecycle(arguments, call_id=call_id, action="resume", target=target)

    async def _cancel_schedule(self, arguments: Mapping[str, Any], *, call_id: str) -> dict[str, Any]:
        return await self._lifecycle(arguments, call_id=call_id, action="cancel")

    async def _delete_schedule(self, arguments: Mapping[str, Any], *, call_id: str) -> dict[str, Any]:
        target = await self._resolve_schedule(arguments)
        return await self._client.delete_schedule(
            tenant_id=self._context.tenant_id,
            schedule_id=uuid.UUID(str(target["schedule_id"])),
            actor_user_id=self._context.actor_user_id,
            idempotency_key=submission_idempotency_key(self._context, call_id),
            trace_id=self._context.trace_id,
        )

    async def _lifecycle(
        self,
        arguments: Mapping[str, Any],
        *,
        call_id: str,
        action: str,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        resolved = target if target is not None else await self._resolve_schedule(arguments)
        reason = arguments.get("reason")
        scope = arguments.get("scope")
        return await self._client.schedule_action(
            tenant_id=self._context.tenant_id,
            schedule_id=uuid.UUID(str(resolved["schedule_id"])),
            actor_user_id=self._context.actor_user_id,
            action=action,
            # 同一次工具调用的重试携带同一个幂等身份；换一次调用就是另一条命令。
            idempotency_key=submission_idempotency_key(self._context, call_id),
            scope=scope if isinstance(scope, str) else None,
            reason=reason if isinstance(reason, str) else None,
            trace_id=self._context.trace_id,
        )

    async def _list_schedules(self, arguments: Mapping[str, Any], *, call_id: str) -> dict[str, Any]:
        return await self._client.list_schedules(
            tenant_id=self._context.tenant_id,
            actor_user_id=self._context.actor_user_id,
            trace_id=self._context.trace_id,
            agent_id=str(self._context.agent.id),
            **_query(arguments),
        )

    async def _get_task(self, arguments: Mapping[str, Any], *, call_id: str) -> dict[str, Any]:
        data = await self._client.get_task(
            tenant_id=self._context.tenant_id,
            task_id=_uuid_arg(arguments, "task_id"),
            trace_id=self._context.trace_id,
            actor_user_id=self._context.actor_user_id,
        )
        return _task_detail(data, activity_messages(self._context.locale))

    async def _list_tasks(self, arguments: Mapping[str, Any], *, call_id: str) -> dict[str, Any]:
        data = await self._client.list_tasks(
            tenant_id=self._context.tenant_id,
            trace_id=self._context.trace_id,
            actor_user_id=self._context.actor_user_id,
            **_query(arguments),
        )
        items = data.get("items") or []
        activity = activity_messages(self._context.locale)
        return {
            **data,
            "items": [
                _task_summary(item, activity) for item in items if isinstance(item, Mapping)
            ],
        }

    async def _cancel_task(self, arguments: Mapping[str, Any], *, call_id: str) -> dict[str, Any]:
        return await self._client.cancel_task(
            tenant_id=self._context.tenant_id,
            task_id=_uuid_arg(arguments, "task_id"),
            trace_id=self._context.trace_id,
            actor_user_id=self._context.actor_user_id,
        )

    async def _answer_task(self, arguments: Mapping[str, Any], *, call_id: str) -> dict[str, Any]:
        interaction_id = _uuid_arg(arguments, "interaction_id")
        expected_task = _uuid_arg(arguments, "task_id")
        response = _object_arg(arguments, "response")
        if response is None:
            raise TaskToolError(
                ErrorCode.COMMON_VALIDATION_ERROR.value,
                "response must be a JSON object",
            )
        data = await self._client.respond_human(
            tenant_id=self._context.tenant_id,
            actor_user_id=self._context.actor_user_id,
            agent_id=self._context.agent.id,
            interaction_id=interaction_id,
            response=response,
            expected_task_id=expected_task,
            idempotency_key=_answer_idempotency_key(self._context, call_id),
            trace_id=self._context.trace_id,
        )
        if str(data.get("execution_id")) != str(expected_task):
            raise TaskToolError(
                ErrorCode.COMMON_VALIDATION_ERROR.value,
                "task_id does not match the interaction",
            )
        return data


def _readable_moment(value: Any, timezone_name: str | None) -> str | None:
    """回执里的触发时刻按调度时区转成用户可读文本；缺失/坏值不猜，交给通用文案。"""
    if not isinstance(value, str) or not value or not timezone_name:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        zone = ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    return f"{moment.astimezone(zone).strftime('%Y-%m-%d %H:%M')} ({timezone_name})"


def _draft_card(response: Mapping[str, Any], *, kind: DraftKind) -> ScheduleDraftPreview:
    """Worker 的 Draft 回执 → 预览事实；坏回执显式失败（不把半条预览写进会话）。"""
    try:
        preview = response["preview"]
        return ScheduleDraftPreview(
            draft_id=uuid.UUID(str(response["draft_id"])),
            draft_hash=response["draft_hash"],
            kind=str(kind),
            preview=SchedulePreview.model_validate(preview),
            expires_at=datetime.fromisoformat(str(response["expires_at"]).replace("Z", "+00:00")),
        )
    except (KeyError, TypeError, ValueError, ValidationError) as exc:
        raise TaskToolError(
            ErrorCode.COMMON_INTERNAL_ERROR.value, "the draft service returned an invalid response",
            sent=True, outcome_known=False, needs_external_action=True,
        ) from exc


def _editable_target(target: Mapping[str, Any]) -> None:
    """终态任务只能新建：不改原时间、也不恢复（design §3.2.10；ONCE 准入失败同理）。"""
    status = target.get("status")
    if status in TERMINAL_SCHEDULE_STATUSES:
        raise TaskToolError(
            ErrorCode.SCHEDULE_STATE_INVALID.value,
            "this schedule already ended; create a new schedule instead of reviving or "
            "rescheduling it",
            {"status": status, "repair": "CREATE_NEW"},
        )


__all__ = [
    "ANSWER_TASK_TOOL",
    "CANCEL_SCHEDULE_TOOL",
    "CANCEL_TASK_TOOL",
    "DRAFT_SCHEDULE_TOOL",
    "DRAFT_SCHEDULE_UPDATE_TOOL",
    "GET_SCHEDULE_TOOL",
    "GET_TASK_TOOL",
    "LIST_SCHEDULES_TOOL",
    "LIST_TASKS_TOOL",
    "PAUSE_SCHEDULE_TOOL",
    "PROMOTE_RUN_TOOL",
    "RESUME_SCHEDULE_TOOL",
    "BackgroundTaskToolSet",
]
