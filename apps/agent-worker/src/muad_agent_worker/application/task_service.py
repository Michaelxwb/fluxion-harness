from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from muad_api import AppError
from muad_api.audit import SENSITIVE_KEY_MARKERS
from muad_api.error_codes import ErrorCode
from muad_common import SharedSettings
from muad_common.task_delivery import CURRENT_TASK_OUTPUT
from muad_contracts import (
    OUTBOUND_CHANNELS,
    REQUIRED_SNAPSHOT_KEYS,
    TASK_SNAPSHOT_SCHEMA_VERSION,
    CreateTaskRequest,
    SkillExecutionMode,
    TaskStatus,
    TerminalStatus,
    TriggerType,
    canonical_json,
    web_surface_channels_from_settings,
)
from muad_contracts.platform_settings import (
    NullPlatformSettingsClient,
    PlatformSettings,
    PlatformSettingsClient,
    TaskSettings,
    validate_task_execution_timeout,
)
from muad_contracts.snapshot import freeze_task_execution_timeout, snapshot_hash, task_execution_timeout
from muad_message_delivery import execution_final_key
from pydantic import JsonValue
from sqlalchemy import String, false, func, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only, with_expression, with_loader_criteria

from ..delivery.records import DeliveryKind, DeliveryState
from ..infrastructure.models.runtime_operations import RuntimeOperation
from ..infrastructure.models.task import DeliveryRoute, TaskDelivery, TaskEvent, TaskExecution
from .delivery_routes import compute_route_hash, upsert_delivery_route
from .platform_settings import resolve_platform_settings
from .runtime_operations import prepare_submission
from .task_events import EntityType, TaskEventType, append_event
from .terminal_tasks import TerminalChange, lock_task_tree, write_terminal

INITIAL_PRIORITY = 100
TERMINAL_STATUSES = (str(TaskStatus.COMPLETED), str(TaskStatus.FAILED), str(TaskStatus.CANCELLED))
CANCELABLE_STATUSES = (
    str(TaskStatus.QUEUED),
    str(TaskStatus.WAITING_EXTERNAL),
    str(TaskStatus.WAITING_HUMAN),
)


# 本人和管理列表共用摘要字段。租约、幂等键等内部字段不参与投影。
_LIST_COLUMNS = (
    TaskExecution.id, TaskExecution.tenant_id, TaskExecution.agent_id, TaskExecution.actor_user_id,
    TaskExecution.schedule_id, TaskExecution.source_run_id, TaskExecution.source_operation_id,
    TaskExecution.source_tool_call_id, TaskExecution.snapshot_hash, TaskExecution.task_type,
    TaskExecution.skill_id, TaskExecution.skill_artifact_id,
    TaskExecution.skill_execution_mode, TaskExecution.status, TaskExecution.trigger_type,
    TaskExecution.schedule_fire_id, TaskExecution.scheduled_at, TaskExecution.wait_kind,
    TaskExecution.wait_payload_json, TaskExecution.input_json, TaskExecution.result_json,
    TaskExecution.result_artifact_id, TaskExecution.error_code, TaskExecution.error_message,
    TaskExecution.failure_class, TaskExecution.attempt, TaskExecution.max_attempts,
    TaskExecution.cancel_requested, TaskExecution.deadline_at, TaskExecution.not_before,
    TaskExecution.create_time, TaskExecution.update_time, TaskExecution.started_at, TaskExecution.finished_at,
)
# 保留 JSON 原始类型，避免把非字符串的 name/key 转成可见文本。
_FIRST_SKILL = func.jsonb_array_element(TaskExecution.execution_snapshot_json["skills"], 0, type_=JSONB)
_LIST_SKILL = func.jsonb_build_object("name", _FIRST_SKILL["name"], "key", _FIRST_SKILL["key"], type_=JSONB)


def _task_page() -> sa.Select[tuple[TaskExecution]]:
    # 内层决定页成员，外层决定展示顺序。同一时刻创建的任务在两层都用唯一 ID 定序。
    page = (
        select(*_LIST_COLUMNS, TaskExecution.execution_snapshot_json)
        .order_by(TaskExecution.create_time.desc(), TaskExecution.id.desc())
        .limit(sa.bindparam("page_size", type_=sa.Integer))
        .offset(sa.bindparam("page_offset", type_=sa.Integer))
        .subquery("task_page")
    )
    task = aliased(TaskExecution, page)
    columns = (getattr(task, column.key) for column in _LIST_COLUMNS)
    return (
        select(task)
        .options(load_only(*columns, raiseload=True), with_expression(task.list_skill, _LIST_SKILL))
        .execution_options(populate_existing=True)
        .order_by(task.create_time.desc(), task.id.desc())
    )


_TASK_PAGE = _task_page()
_TASK_COUNT = select(func.count()).select_from(TaskExecution)
_IMMEDIATE_ROUTE_HASH = (
    select(DeliveryRoute.route_hash)
    .where(
        DeliveryRoute.id == TaskExecution.immediate_route_id,
        DeliveryRoute.tenant_id == TaskExecution.tenant_id,
        DeliveryRoute.platform_user_id == TaskExecution.actor_user_id,
        DeliveryRoute.is_deleted.is_(False),
    )
    .scalar_subquery()
)
_BACKGROUND_ONLY = (
    TaskExecution.trigger_type == str(TriggerType.IMMEDIATE),
    TaskExecution.schedule_id.is_(None),
    TaskExecution.parent_id.is_(None),
    TaskExecution.source_run_id.is_not(None),
)
_CHILD_COLUMNS = load_only(
    TaskExecution.id, TaskExecution.status, TaskExecution.item_key, TaskExecution.create_time, raiseload=True,
)
_PAGE_FACTS = sa.text(f"""
    SELECT e.id, e.parent_id, e.status,
           EXISTS (
               SELECT 1 FROM runtime.artifact a
               WHERE a.task_id = e.id AND a.logical_file_id IS NOT NULL AND {CURRENT_TASK_OUTPUT}
           ) AS has_artifacts
    FROM task.task_execution e
    WHERE e.tenant_id = :tenant_id AND NOT e.is_deleted
      AND (e.id = ANY(CAST(:task_ids AS uuid[])) OR e.parent_id = ANY(CAST(:task_ids AS uuid[])))
""")


@dataclass(slots=True)
class TaskProgress:
    child_total: int = 0
    child_finished: int = 0
    has_artifacts: bool = False


def _task_scope(
    tenant_id: str,
    status: TaskStatus | None,
    trigger_type: TriggerType | None,
    agent_id: uuid.UUID | None,
    agent_ids: Sequence[uuid.UUID] | None,
    background_only: bool,
) -> list[sa.ColumnElement[bool]]:
    conditions: list[sa.ColumnElement[bool]] = [
        TaskExecution.tenant_id == tenant_id,
        TaskExecution.is_deleted.is_(False),
    ]
    if status is not None:
        conditions.append(TaskExecution.status == str(status))
    if trigger_type is not None:
        conditions.append(TaskExecution.trigger_type == str(trigger_type))
    if agent_id is not None:
        conditions.append(TaskExecution.agent_id == agent_id)
    if agent_ids is not None:
        conditions.append(TaskExecution.agent_id.in_(tuple(agent_ids)))
    if background_only:
        conditions.extend(_BACKGROUND_ONLY)
    return conditions


def _has_sensitive_key(value: Any) -> bool:
    """递归查找密钥类字段名。

    按后缀匹配而不是子串匹配：密钥字段的命名总以 marker 结尾（`api_key`、
    `bot_secret`、`access_token`），而 `max_tokens`、`prompt_template_version`
    这类合法字段不应被误判。
    """
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower().endswith(SENSITIVE_KEY_MARKERS) or _has_sensitive_key(item):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_has_sensitive_key(item) for item in value)
    return False


def validate_execution_snapshot(snapshot: dict[str, Any]) -> None:
    """快照必须冻结必需版本键，且不得携带任何密钥（设计 §3.3.3）。"""
    if any(key not in snapshot for key in REQUIRED_SNAPSHOT_KEYS):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    if _has_sensitive_key(snapshot):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)


def _creation_identity(payload: CreateTaskRequest) -> dict[str, object]:
    source = payload.runtime_operation
    return {
        "tenant_id": payload.tenant_id,
        "idempotency_key": payload.idempotency_key,
        "agent_id": payload.agent_id,
        "actor_user_id": payload.actor_user_id,
        "task_type": str(payload.task_type),
        "skill_id": payload.skill_id,
        "skill_artifact_id": payload.skill_artifact_id,
        "skill_execution_mode": str(payload.skill_execution_mode or SkillExecutionMode.ASYNC),
        "trigger_type": str(TriggerType.IMMEDIATE),
        "source_run_id": payload.source_run_id,
        "source_operation_id": source.operation_id if source else None,
        "source_tool_call_id": source.source_tool_call_id if source else None,
        "completion_mode": source.completion_mode if source else None,
    }


def _verified_execution(
    task: TaskExecution | None, payload: CreateTaskRequest, operation: RuntimeOperation | None,
) -> TaskExecution:
    """已有执行也可能从未登记过回执。只复用已核实的原任务和原操作。"""
    if task is None:
        raise AppError(ErrorCode.COMMON_CONFLICT)
    if (
        task.parent_id is not None
        or any(getattr(task, name) != value for name, value in _creation_identity(payload).items())
        or (task.immediate_route_id is None) != (payload.delivery_route is None)
        or (operation is not None and operation.task_id != task.id)
        or canonical_json(task.input_json) != canonical_json(payload.input)
        or (operation is None and not _matches_creation_snapshot(task, payload))
    ):
        raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
    return task


class TaskService:
    def __init__(
        self,
        session: AsyncSession,
        settings: SharedSettings | None = None,
        settings_client: PlatformSettingsClient | None = None,
    ) -> None:
        self._session = session
        self._settings = settings or SharedSettings()
        self._settings_client: PlatformSettingsClient = settings_client or NullPlatformSettingsClient()

    async def create(self, payload: CreateTaskRequest) -> TaskExecution:
        validate_execution_snapshot(payload.execution_snapshot)
        operation = await prepare_submission(self._session, payload)
        existing = await self._find_by_idempotency_key(payload)
        if existing is not None:
            return _verified_execution(existing, payload, operation)
        # 任务创建边界取一次平台设置快照：新 Task 用它冻结默认，存量行一律不动。
        settings = await self._task_settings(payload.tenant_id)
        route_id = await self._resolve_route(payload)
        local_channels = web_surface_channels_from_settings(self._settings)
        channel = payload.delivery_route.channel if payload.delivery_route else None
        if channel is not None and channel not in local_channels and channel not in OUTBOUND_CHANNELS:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR, data={"reason": "UNKNOWN_CHANNEL"})
        values = self._creation_values(payload, settings.task, egress_enabled=settings.egress.enabled)
        values["immediate_route_id"] = route_id
        statement = (
            pg_insert(TaskExecution)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[TaskExecution.tenant_id, TaskExecution.idempotency_key],
                index_where=TaskExecution.is_deleted == false(),
            )
            .returning(TaskExecution.id)
        )
        inserted_id = (await self._session.execute(statement)).scalar_one_or_none()
        if inserted_id is None:
            deduped = await self._find_by_idempotency_key(payload, resolved_route_id=route_id)
            return _verified_execution(deduped, payload, operation)
        await append_event(
            self._session,
            tenant_id=payload.tenant_id,
            entity_type=EntityType.EXECUTION,
            entity_id=inserted_id,
            event_type=TaskEventType.QUEUED,
            payload={"idempotency_key": payload.idempotency_key},
        )
        await self._session.flush()
        task = await self._session.get(TaskExecution, inserted_id)
        if task is None:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        if route_id is not None and channel in local_channels:
            await enqueue_execution_delivery(
                self._session, tenant_id=payload.tenant_id, task_id=task.id, route_id=route_id
            )
        if operation is not None:
            operation.task_id = task.id
            await self._session.flush()
        return task

    def _creation_values(
        self,
        payload: CreateTaskRequest,
        task_settings: TaskSettings,
        *,
        egress_enabled: bool = False,
    ) -> dict[str, object]:
        task_id = uuid.uuid4()
        now = datetime.now(UTC)
        snapshot, frozen_hash = _creation_snapshot(
            payload, task_settings.execution_timeout_sec, egress_enabled,
        )
        return {
            "id": task_id,
            **_creation_identity(payload),
            "status": str(TaskStatus.QUEUED),
            "input_json": payload.input,
            "execution_snapshot_schema_version": (
                payload.execution_snapshot_schema_version
                if payload.runtime_operation
                else TASK_SNAPSHOT_SCHEMA_VERSION
            ),
            "execution_snapshot_json": snapshot,
            "snapshot_hash": frozen_hash,
            "priority": INITIAL_PRIORITY,
            "attempt": 0,
            "max_attempts": 1 if payload.runtime_operation else task_settings.max_attempts,
            "not_before": now,
            "deadline_at": _task_deadline(payload, task_settings, now),
        }

    async def get(
        self, tenant_id: str, task_id: uuid.UUID, *, actor_user_id: uuid.UUID | None = None
    ) -> TaskExecution:
        """跨租户或（声明 actor 时）非本人的 Task 一律视为不存在，不泄露存在性。"""
        conditions: list[Any] = [
            TaskExecution.id == task_id,
            TaskExecution.tenant_id == tenant_id,
            TaskExecution.is_deleted.is_(False),
        ]
        if actor_user_id is not None:
            conditions.append(TaskExecution.actor_user_id == actor_user_id)
        task = (await self._session.execute(select(TaskExecution).where(*conditions))).scalar_one_or_none()
        if task is None:
            raise AppError(ErrorCode.COMMON_NOT_FOUND)
        return task

    async def detail(
        self, tenant_id: str, task_id: uuid.UUID, *, actor_user_id: uuid.UUID | None = None
    ) -> tuple[TaskExecution, list[TaskEvent], list[TaskExecution]]:
        """任务详情：本体 + Timeline（seq 升序）+ 直接子任务。

        三条有界查询而不是按行展开，避免列表/详情出现 N+1。
        """
        task = await self.get(tenant_id, task_id, actor_user_id=actor_user_id)
        events = (
            (
                await self._session.execute(
                    select(TaskEvent)
                    .where(
                        TaskEvent.entity_type == EntityType.EXECUTION.value,
                        TaskEvent.entity_id == task.id,
                        TaskEvent.is_deleted.is_(False),
                    )
                    .order_by(TaskEvent.seq.asc())
                )
            )
            .scalars()
            .all()
        )
        children = (
            (
                await self._session.execute(
                    select(TaskExecution)
                    .options(_CHILD_COLUMNS)
                    .where(
                        TaskExecution.parent_id == task.id,
                        TaskExecution.tenant_id == tenant_id,
                        TaskExecution.is_deleted.is_(False),
                    )
                    .order_by(TaskExecution.create_time.asc())
                )
            )
            .scalars()
            .all()
        )
        return task, list(events), list(children)

    async def list(
        self,
        tenant_id: str,
        *,
        status: TaskStatus | None = None,
        trigger_type: TriggerType | None = None,
        agent_id: uuid.UUID | None = None,
        agent_ids: Sequence[uuid.UUID] | None = None,
        background_only: bool = False,
        actor_user_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        schedule_id: uuid.UUID | None = None,
        keyword: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        deadline_from: datetime | None = None,
        deadline_to: datetime | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[TaskExecution], int]:
        conditions = _task_scope(tenant_id, status, trigger_type, agent_id, agent_ids, background_only)
        if actor_user_id is not None:
            conditions.append(TaskExecution.actor_user_id == actor_user_id)
        if skill_id is not None:
            conditions.append(TaskExecution.skill_id == skill_id)
        if schedule_id is not None:
            conditions.append(TaskExecution.schedule_id == schedule_id)
        if keyword is not None and keyword.strip():
            # 任务没有名称；用户手里通常只有短 id，按 UUID 文本做包含匹配。
            conditions.append(TaskExecution.id.cast(String).ilike(f"%{keyword.strip()}%"))
        if start_time is not None:
            conditions.append(TaskExecution.create_time >= start_time)
        if end_time is not None:
            conditions.append(TaskExecution.create_time <= end_time)
        if deadline_from is not None:
            conditions.append(TaskExecution.deadline_at >= deadline_from)
        if deadline_to is not None:
            conditions.append(TaskExecution.deadline_at <= deadline_to)
        # 筛选只作用于分页前的实体。外层别名仅负责页内投影。
        stmt = _TASK_PAGE.options(
            with_loader_criteria(TaskExecution, sa.and_(*conditions), propagate_to_loaders=False)
        )
        params = {"page_size": page_size, "page_offset": (page - 1) * page_size}
        items = (await self._session.scalars(stmt, params)).all()
        count = _TASK_COUNT.where(*conditions)
        total = (await self._session.execute(count)).scalar_one()
        return list(items), int(total)

    async def page_progress(
        self, tenant_id: str, task_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, TaskProgress]:
        """进度和文件标记共用一次读取。父子同页时仅向上报告本行文件，避免计入孙任务。"""
        if not task_ids:
            return {}
        progress = {task_id: TaskProgress() for task_id in task_ids}
        rows = await self._session.execute(_PAGE_FACTS, {"tenant_id": tenant_id, "task_ids": task_ids})
        for task_id, parent_id, status, has_artifacts in rows:
            if has_artifacts and task_id in progress:
                progress[task_id].has_artifacts = True
            if parent_id in progress:
                parent = progress[parent_id]
                parent.child_total += 1
                parent.child_finished += status in TERMINAL_STATUSES
                parent.has_artifacts |= has_artifacts
        return progress

    async def cancel(
        self, tenant_id: str, task_id: uuid.UUID, *, actor_user_id: uuid.UUID | None = None
    ) -> tuple[str, bool]:
        """Lock operation/ancestors before the Task and persist cooperative cancellation.

        Idle Tasks settle atomically with the terminal event/outbox; RUNNING Tasks
        retain their state and get cancel_requested. The row lock covers the status
        decision so a concurrent claim cannot make a cancel intent disappear.
        """
        task = await self.get(tenant_id, task_id, actor_user_id=actor_user_id)
        await lock_task_tree(self._session, task)
        await self._session.refresh(task, with_for_update=True)
        if task.status in TERMINAL_STATUSES:
            if task.status == str(TaskStatus.CANCELLED):
                return str(TaskStatus.CANCELLED), bool(task.cancel_requested)
            raise AppError(ErrorCode.REVISION_CONFLICT)
        now = datetime.now(UTC)
        settled = await self._apply_cancel_intent(task, now)
        if settled is None:
            # 唯一会落空的情况：并发把它推进到终态了（语句只匹配非终态行）。
            await self._session.refresh(task)
            if task.status == str(TaskStatus.CANCELLED):
                return str(TaskStatus.CANCELLED), True
            raise AppError(ErrorCode.REVISION_CONFLICT)
        await self._session.refresh(task)
        await self._record_cancel(task, settled=settled, now=now)
        return (str(TaskStatus.CANCELLED) if settled else str(TaskStatus.RUNNING)), True

    async def _apply_cancel_intent(self, task: TaskExecution, now: datetime) -> bool | None:
        """原子落下取消意图，返回「是否已就地为终态」；行已不在非终态时返回 None。"""
        if task.status in CANCELABLE_STATUSES:
            written = await write_terminal(
                self._session,
                task,
                TerminalChange(status=TerminalStatus.CANCELLED, cancel_requested=True),
                now,
                conditions=(TaskExecution.status.in_(CANCELABLE_STATUSES),),
            )
            return True if written else None
        changed = await self._session.scalar(
            update(TaskExecution)
            .where(
                TaskExecution.id == task.id,
                TaskExecution.tenant_id == task.tenant_id,
                TaskExecution.status == str(TaskStatus.RUNNING),
                TaskExecution.is_deleted.is_(False),
            )
            .values(cancel_requested=True, update_time=now)
            .returning(TaskExecution.id)
        )
        return False if changed is not None else None

    async def _record_cancel(self, task: TaskExecution, *, settled: bool, now: datetime) -> None:
        """按需级联——状态本身已由 `_apply_cancel_intent` 落库，这里只做随附动作。

        RUNNING 的协作取消只落 `cancel_requested=true`（§3.5.10 没有“取消请求”事件），
        真正的 CANCELLED 事件由持有 lease 的 Worker 在协作停止时写。
        """
        # 局部导入：batch_fanout/batch_fanin 依赖本模块的常量，顶层导入会形成环。
        from .batch_fanin import settle_child
        from .task_cancel import cancel_children

        await cancel_children(self._session, task, now)
        if settled:
            # 取消掉的是一个 Parent：它自己终态了，扇入要看一眼 Child 是否都已终态。
            await settle_child(self._session, task, now)

    async def _find_by_idempotency_key(
        self, payload: CreateTaskRequest, *, resolved_route_id: uuid.UUID | None = None,
    ) -> TaskExecution | None:
        conditions = (
            TaskExecution.tenant_id == payload.tenant_id,
            TaskExecution.idempotency_key == payload.idempotency_key,
            TaskExecution.is_deleted == false(),
        )
        route = payload.delivery_route
        # 操作已核对完整请求指纹。普通任务只在尚未解析路由时随命中的执行读原目标。
        if route is not None and payload.runtime_operation is None and resolved_route_id is None:
            stmt: sa.Select[tuple[TaskExecution, str | None]] = select(
                TaskExecution, _IMMEDIATE_ROUTE_HASH,
            ).where(*conditions)
            row = (await self._session.execute(stmt)).tuples().one_or_none()
            if row is None:
                return None
            task, digest = row
            if digest != compute_route_hash(payload.tenant_id, payload.actor_user_id, route):
                raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
            return task
        existing = (await self._session.scalars(select(TaskExecution).where(*conditions))).one_or_none()
        if (
            existing is not None and resolved_route_id is not None
            and existing.immediate_route_id != resolved_route_id
        ):
            raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH)
        return existing

    async def _task_settings(self, tenant_id: str) -> PlatformSettings:
        """任务默认的唯一来源：该租户当前平台设置（源不可读即明确失败，RULE-06）。"""
        snapshot = await self._settings_client.fetch_snapshot(tenant_id=tenant_id)
        return resolve_platform_settings(snapshot, batch_platform_limit=self._settings.batch_platform_limit)

    async def _resolve_route(self, payload: CreateTaskRequest) -> uuid.UUID | None:
        if payload.delivery_route is None:
            return None
        return await upsert_delivery_route(
            self._session,
            tenant_id=payload.tenant_id,
            platform_user_id=payload.actor_user_id,
            route=payload.delivery_route,
        )


async def enqueue_execution_delivery(
    session: AsyncSession,
    *,
    tenant_id: str,
    task_id: uuid.UUID,
    route_id: uuid.UUID,
) -> None:
    """本地流立即任务的站内入箱意图（design §3.2）；外部目标由 outbox 交接。

    执行终态由投递边界读取，不写回 Execution；这里的 `PUSH` 指站内持久收件箱。
    稳定键归 `delivery.records`——同键重放不新增。
    """
    delivery_id = (
        await session.execute(
            pg_insert(TaskDelivery)
            .values(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                execution_id=task_id,
                delivery_route_id=route_id,
                delivery_kind=str(DeliveryKind.PUSH),
                delivery_key=execution_final_key(task_id),
                status=str(DeliveryState.PENDING),
                attempt_count=0,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    TaskDelivery.tenant_id,
                    TaskDelivery.delivery_key,
                    TaskDelivery.delivery_route_id,
                ],
                index_where=TaskDelivery.is_deleted == false(),
            )
            .returning(TaskDelivery.id)
        )
    ).scalar_one_or_none()
    if delivery_id is None:
        return
    await append_event(
        session,
        tenant_id=tenant_id,
        entity_type=EntityType.DELIVERY,
        entity_id=delivery_id,
        event_type=TaskEventType.ENQUEUED,
        payload={"kind": str(DeliveryKind.PUSH), "execution_id": str(task_id)},
    )


def _matches_creation_snapshot(task: TaskExecution, payload: CreateTaskRequest) -> bool:
    """普通任务的超时和出站能力由首次创建冻结。重试不得复查当前平台设置。"""
    stored = task.execution_snapshot_json
    egress_enabled = stored.get("egress_enabled", False)
    if type(egress_enabled) is not bool:
        return False
    try:
        timeout_sec = task_execution_timeout(stored)
    except ValueError as exc:
        raise AppError(ErrorCode.IDEMPOTENCY_MISMATCH) from exc
    _, digest = _creation_snapshot(payload, timeout_sec, egress_enabled)
    return digest == task.snapshot_hash


def _creation_snapshot(
    payload: CreateTaskRequest, timeout_sec: int, egress_enabled: bool,
) -> tuple[dict[str, JsonValue], str]:
    snapshot = payload.execution_snapshot
    try:
        if payload.runtime_operation is not None:
            task_execution_timeout(snapshot)
            frozen_egress = snapshot.get("egress_enabled")
            if type(frozen_egress) is not bool and (egress_enabled or "egress_enabled" in snapshot):
                raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
            return snapshot, payload.snapshot_hash
        # 入站快照若已带冻结超时，先校验其 schema 范围；越界不得被创建期策略静默覆盖。
        budget = snapshot.get("budget")
        if isinstance(budget, dict) and "execution_timeout_sec" in budget:
            validate_task_execution_timeout(budget["execution_timeout_sec"])
        frozen = freeze_task_execution_timeout(snapshot, timeout_sec)
    except ValueError as exc:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from exc
    if egress_enabled or "egress_enabled" in frozen:
        frozen["egress_enabled"] = egress_enabled
    return frozen, snapshot_hash(frozen)


def _task_deadline(payload: CreateTaskRequest, settings: TaskSettings, now: datetime) -> datetime:
    deadline = now + timedelta(hours=settings.default_deadline_hours)
    source = payload.runtime_operation
    if source is None or source.completion_mode.value == "DETACH":
        return deadline
    budget = payload.execution_snapshot.get("budget")
    value = budget.get("run_deadline_at") if isinstance(budget, dict) else None
    if not isinstance(value, str):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    try:
        run_deadline = datetime.fromisoformat(value)
    except ValueError as exc:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from exc
    if run_deadline.tzinfo is None:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    return min(deadline, run_deadline)
