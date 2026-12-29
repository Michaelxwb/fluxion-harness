"""定时任务的有界读取面（scheduled-task-v2 §3.3.12 / API-07/08/09）。

只做投影，不做业务：所有查询都按 `tenant + owner（+ 授权 Agent 集合）` 过滤，跨租户/跨用户/
撤销授权一律不可见（返回 404 的判定在 API 层）。列表页用**固定条数的批量查询**拼装名称、
最近 Fire 与待处理标记，不做 N+1；分页排序稳定（`update_time DESC, id`），不会重复或丢页。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, Literal, cast

import sqlalchemy as sa
from muad_common.task_delivery import FINAL_MESSAGES_SQL, business_status, delivery_summary, target_status
from muad_contracts import (
    CHANNEL_DISPLAY_LABELS,
    AgentTurnPayload,
    DeliveryIntent,
    DeliveryRouteInput,
    DraftContext,
    DstEvent,
    DstEventType,
    DstResolution,
    ExecutionDetail,
    FailureClass,
    FireHistoryPage,
    FireItem,
    FireStatus,
    HistoryRetention,
    LastFireSummary,
    MemoryMode,
    PendingAttentionItem,
    PendingHumanItem,
    PendingPage,
    ReminderPayload,
    ScheduleDetail,
    ScheduleEndReason,
    ScheduleListItem,
    ScheduleMode,
    SchedulePayload,
    SchedulePolicy,
    SessionTarget,
    SkillPlanPayload,
    TaskArtifactDeliveryRef,
    TaskArtifactRef,
    TaskCenterBadges,
    TaskChildItem,
    TaskChildPage,
    TaskResultCounts,
    TaskStatus,
    TaskType,
    WaitKind,
    parse_schedule_payload,
)
from muad_contracts.enums import ScheduleStatus
from muad_contracts.scheduling import BusinessStatus, DeliverySummary, ScheduleDestination
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.selectable import LateralFromClause

from ..infrastructure.models.task import (
    DeliveryRoute,
    ScheduleFire,
    TaskDelivery,
    TaskEvent,
    TaskExecution,
    TaskHumanInteraction,
    TaskMessageOutbox,
    TaskSchedule,
    TaskScheduleRevision,
)
from .schedule_destination import destination_for
from .task_outputs import CURRENT_TASK_OUTPUT

DST_EVENT_TYPES = ("DST_GAP_SKIPPED", "DST_FOLD_SECOND_SKIPPED")

OUTBOX_PENDING = "PENDING"
#: 安全标签：只显示通道名，不拼接 bot/user/conversation 等内部 ID。
UNKNOWN_TARGET_LABEL = "未知目标"


def _task_type(value: str) -> TaskType:
    try:
        return TaskType(value)
    except ValueError:
        return TaskType.SKILL


def _skill_name(execution: TaskExecution) -> str:
    snapshot = execution.execution_snapshot_json or {}
    skills = snapshot.get("skills") if isinstance(snapshot, dict) else None
    if isinstance(skills, list) and skills:
        first = skills[0]
        if isinstance(first, dict):
            name = first.get("name") or first.get("key")
            if isinstance(name, str) and name.strip():
                return name.strip()
    return f"{execution.task_type} {str(execution.id)[:8]}"


def _result_counts(result: Any) -> TaskResultCounts:
    row = result if isinstance(result, dict) else {}
    values = [row.get(key) for key in ("total", "succeeded", "failed", "cancelled")]
    return TaskResultCounts(
        total=values[0] if isinstance(values[0], int) and values[0] >= 0 else 0,
        succeeded=values[1] if isinstance(values[1], int) and values[1] >= 0 else 0,
        failed=values[2] if isinstance(values[2], int) and values[2] >= 0 else 0,
        cancelled=values[3] if isinstance(values[3], int) and values[3] >= 0 else 0,
    )


def _partial_failure(execution: TaskExecution, counts: TaskResultCounts) -> bool:
    row = execution.result_json if isinstance(execution.result_json, dict) else {}
    return (
        execution.status == TaskStatus.COMPLETED.value
        and execution.task_type == TaskType.BATCH.value
        and row.get("mode") == "BEST_EFFORT"
        and counts.failed > 0
    )


def _error_summary(execution: TaskExecution) -> str | None:
    value = execution.error_message or ""
    first = value.splitlines()[0].strip() if value else ""
    if not first:
        return execution.error_code
    return first[:200]


def _target_label(route_json: Any) -> str:
    """投递目标的安全标签（不暴露 route 里的内部 ID）。"""
    channel = route_json.get("channel") if isinstance(route_json, dict) else None
    if not isinstance(channel, str) or not channel:
        return UNKNOWN_TARGET_LABEL
    return CHANNEL_DISPLAY_LABELS.get(channel, UNKNOWN_TARGET_LABEL)


def _payload_artifact_ids(payload_json: Any) -> list[uuid.UUID]:
    """消息快照里的附件身份；缺 artifact_id 的历史/坏载荷跳过而不是伪造目标。"""
    payload = payload_json if isinstance(payload_json, dict) else {}
    raw = payload.get("attachments")
    if not isinstance(raw, list):
        return []
    artifact_ids: list[uuid.UUID] = []
    for item in raw:
        value = item.get("artifact_id") if isinstance(item, dict) else None
        if value is None:
            continue
        try:
            artifact_ids.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    return artifact_ids


def _attachment_part_results(
    delivery_result: object, artifact_count: int
) -> dict[int, tuple[str, str | None]]:
    """附件状态与错误码取自同一分项，缺分项时才回退消息级回执。

    `delivery_result` 可能是 JSONB 字典或文本；只接受 `ATTACHMENT` 分项，ordinal 与
    载荷附件顺序一致（正文固定为 0，附件从 1 开始）。
    """
    payload = delivery_result
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    result = payload.get("result") if isinstance(payload, dict) else None
    parts = result.get("parts") if isinstance(result, dict) else None
    if not isinstance(parts, list):
        return {}
    results: dict[int, tuple[str, str | None]] = {}
    for part in parts:
        if not isinstance(part, dict) or part.get("kind") != "ATTACHMENT":
            continue
        ordinal, status = part.get("ordinal"), part.get("status")
        if isinstance(ordinal, int) and 1 <= ordinal <= artifact_count and isinstance(status, str):
            reason = part.get("reason_code")
            results[ordinal] = status, reason if status != "DELIVERED" and isinstance(reason, str) else None
    return results


def _delivery_ref(
    *,
    target_key: str,
    target_label: str,
    status: str,
    error_code: str | None,
    retryable: bool,
    fallback_url: str | None = None,
) -> TaskArtifactDeliveryRef:
    return TaskArtifactDeliveryRef(
        target_key=target_key,
        target_label=target_label,
        status=status,  # type: ignore[arg-type]
        error_code=error_code,
        retryable=retryable,
        fallback_url=fallback_url,
    )


def _child_label(execution: TaskExecution) -> str:
    payload = execution.input_json if isinstance(execution.input_json, dict) else {}
    for key in ("label", "name", "title", "customer", "target", "item_key"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:120]
    if execution.item_key:
        return execution.item_key
    return f"子任务 {str(execution.id)[:8]}"


@dataclass(frozen=True, slots=True)
class DeliveryRouteScope:
    """一条入站消息的精确来源：只匹配**推到这个会话**的问题（design §3.2.6）。"""

    channel: str
    bot_id: str
    external_user_id: str | None = None
    external_conversation_id: str | None = None


def _dependencies(payload: SchedulePayload) -> list[str]:
    if isinstance(payload, ReminderPayload):
        return []
    if isinstance(payload, SkillPlanPayload):
        return [f"SKILL:{payload.skill_id}"]
    return list(payload.tools_allow)


def _budget_source(payload: SchedulePayload) -> Literal["PLATFORM", "NONE"]:
    """预算来源：AGENT_TURN 跟随平台设置；其余 payload 不消费模型预算。"""
    return "PLATFORM" if isinstance(payload, AgentTurnPayload) else "NONE"


def _tools_allow(tools_policy: dict[str, Any]) -> list[str]:
    raw = tools_policy.get("tools_allow") if isinstance(tools_policy, dict) else None
    return [str(entry) for entry in raw] if isinstance(raw, list) else []


def _context(context_json: dict[str, Any]) -> DraftContext:
    return DraftContext(
        parameters=dict(context_json.get("parameters") or {}),
        output=dict(context_json.get("output") or {}),
    )


@dataclass(frozen=True, slots=True)
class HistoryWindow:
    """读面用于保留提示的清理边界（来源是平台设置的 schedule 分组，不在此重述默认值）。"""

    fire_history_days: int
    execution_history_days: int

    def retention(self, now: datetime, oldest: datetime | None) -> HistoryRetention:
        return HistoryRetention(
            fire_history_days=self.fire_history_days,
            execution_history_days=self.execution_history_days,
            cleaned_before=now - timedelta(days=self.fire_history_days),
            oldest_retained_at=oldest,
        )


@dataclass(frozen=True, slots=True)
class ExecutionRunFacts:
    """一次执行的读取事实：结束时间、最后投递、OUTPUT 产物数。"""

    finished_at: datetime | None
    last_delivered_at: datetime | None
    artifact_count: int
    result_status: BusinessStatus | None
    delivery_summary: DeliverySummary


def _run_facts(
    rows: list[dict[str, object]]
) -> ExecutionRunFacts:
    finished = rows[0]["finished_at"]
    count = rows[0]["artifact_count"]
    if not isinstance(count, int) or (finished is not None and not isinstance(finished, datetime)):
        raise ValueError("Invalid execution facts")
    times = (at for row in rows if isinstance(at := row["delivered_at"], datetime))
    return ExecutionRunFacts(
        finished_at=finished,
        last_delivered_at=max(times, default=None),
        artifact_count=count,
        result_status=business_status(rows[0]["result_status"]),
        delivery_summary=delivery_summary(rows, has_outputs=bool(count)),
    )


def _duration_ms(scheduled_at: datetime, facts: ExecutionRunFacts | None) -> int | None:
    """端到端耗时：计划触发 → 最后投递（无投递回退执行结束）。未结束返回 None。"""
    if facts is None:
        return None
    end = facts.last_delivered_at or facts.finished_at
    if end is None:
        return None
    return max(0, int(round((end - scheduled_at).total_seconds() * 1000)))


def schedule_revision_on(
    revision_id: uuid.UUID | InstrumentedAttribute[uuid.UUID | None],
) -> sa.ColumnElement[bool]:
    """读面传当前指针，执行面传冻结的修订 ID。两者均要求计划、租户和有效性一致。"""
    return sa.and_(
        TaskScheduleRevision.id == revision_id,
        TaskScheduleRevision.schedule_id == TaskSchedule.id,
        TaskScheduleRevision.tenant_id == TaskSchedule.tenant_id,
        TaskScheduleRevision.is_deleted.is_(False),
    )


def visible_schedules(
    tenant_id: str | sa.BindParameter[str],
    owner_user_id: uuid.UUID | sa.BindParameter[uuid.UUID] | None,
    agent_ids: Sequence[uuid.UUID] | sa.BindParameter[Sequence[uuid.UUID]] | None,
) -> sa.Select[tuple[TaskSchedule, TaskScheduleRevision]]:
    query = (
        select(TaskSchedule, TaskScheduleRevision)
        .select_from(TaskSchedule)
        .join(TaskScheduleRevision, schedule_revision_on(TaskSchedule.current_revision_id))
        .where(TaskSchedule.tenant_id == tenant_id, TaskSchedule.is_deleted.is_(False))
    )
    if owner_user_id is not None:
        query = query.where(TaskSchedule.owner_user_id == owner_user_id)
    if agent_ids is not None:
        query = query.where(TaskSchedule.agent_id.in_(agent_ids))
    return query


def _counted_page[Aggregate, *Columns](
    ordered: sa.Select[tuple[*Columns]], *aggregates: sa.ColumnElement[Aggregate],
) -> sa.Subquery:
    """同一语句快照，越界仍保留计数行。调用方按页的排序键恢复外层顺序。"""
    count = ordered.order_by(None).with_only_columns(
        func.count().label("total"), *aggregates, maintain_column_froms=True
    ).subquery()
    items = ordered.limit(sa.bindparam("size", type_=sa.Integer)).offset(
        sa.bindparam("offset", type_=sa.BigInteger)
    ).subquery()
    return select(count, items).select_from(count.outerjoin(items, sa.true())).subquery()


def _pending_source(
    *, human: bool, owner: bool, agents: bool, route: bool = False,
) -> sa.Select[tuple[uuid.UUID]]:
    """列表与徽标共用同一可见范围。仅聊天来源依赖执行冻结的修订。"""
    source = TaskHumanInteraction if human else TaskSchedule
    query = select(source.id).select_from(source).where(
        source.tenant_id == sa.bindparam("tenant"),
        source.is_deleted.is_(False),
    )
    if owner:
        query = query.where(source.owner_user_id == sa.bindparam("owner"))
    if agents:
        query = query.where(source.agent_id.in_(sa.bindparam("agents", expanding=True)))
    if not human:
        return query.where(TaskSchedule.status == ScheduleStatus.NEEDS_ATTENTION.value)
    query = (
        query.join(TaskExecution, TaskExecution.id == TaskHumanInteraction.execution_id)
        .join(TaskSchedule, TaskSchedule.id == TaskExecution.schedule_id)
        .where(
            TaskHumanInteraction.status == "OPEN",
            TaskExecution.is_deleted.is_(False),
            TaskExecution.tenant_id == TaskSchedule.tenant_id,
            TaskExecution.actor_user_id == TaskSchedule.owner_user_id,
            TaskExecution.agent_id == TaskSchedule.agent_id,
            # 交互和执行分别与计划核属，避免把助手分布误作两次独立筛选。
            sa.tuple_(
                TaskHumanInteraction.tenant_id, TaskHumanInteraction.owner_user_id,
                TaskHumanInteraction.agent_id,
            ).is_not_distinct_from(sa.tuple_(
                TaskSchedule.tenant_id, TaskSchedule.owner_user_id, TaskSchedule.agent_id,
            )),
            TaskSchedule.is_deleted.is_(False),
        )
    )
    if not route:
        return query
    user = sa.bindparam("external_user", type_=sa.String)
    return (
        query.join(TaskScheduleRevision, schedule_revision_on(TaskExecution.schedule_revision_id))
        .join(DeliveryRoute, DeliveryRoute.id == TaskScheduleRevision.delivery_route_id)
        .where(
            DeliveryRoute.tenant_id == TaskSchedule.tenant_id,
            DeliveryRoute.is_deleted.is_(False),
            DeliveryRoute.channel == sa.bindparam("channel"),
            DeliveryRoute.bot_id == sa.bindparam("bot"),
            sa.or_(user.is_(None), DeliveryRoute.external_user_id == user),
            DeliveryRoute.external_conversation_id.is_not_distinct_from(sa.bindparam("conversation")),
        )
    )


def _pending_projection(
    *, human: bool, owner: bool, agents: bool, route: bool,
) -> sa.Select[tuple[object, ...]]:
    query = _pending_source(human=human, owner=owner, agents=agents, route=route)
    return query.with_only_columns(
        TaskSchedule.id.label("schedule_id"), TaskSchedule.name,
        (TaskHumanInteraction.id if human else sa.null()).label("interaction_id"),
        (TaskHumanInteraction.execution_id if human else sa.null()).label("execution_id"),
        (TaskHumanInteraction.deadline_at if human else sa.null()).label("deadline_at"),
        (TaskHumanInteraction.question if human else sa.null()).label("question"),
        (TaskHumanInteraction.input_schema if human else sa.null()).label("input_schema"),
        (sa.null() if human else TaskSchedule.attention_reason).label("reason"),
    )


def _pending_order(source: sa.Subquery | sa.CTE) -> tuple[
    sa.ColumnElement[bool], sa.ColumnElement[uuid.UUID],
    sa.ColumnElement[datetime], sa.ColumnElement[uuid.UUID],
]:
    cols = source.c
    return cols.interaction_id.is_(None), cols.schedule_id, cols.deadline_at, cols.interaction_id


@lru_cache(maxsize=24)
def _pending_page(
    *, kind: Literal["HUMAN", "NEEDS_ATTENTION"] | None, owner: bool, agents: bool, route: bool,
) -> sa.Select[tuple[object, ...]]:
    """两个消费者在同一 SQL 快照共享裁剪过的列，查询结构中不保存请求值。"""
    sources = [
        _pending_projection(human=human, owner=owner, agents=agents, route=route)
        for name, human in (("HUMAN", True), ("NEEDS_ATTENTION", False))
        if kind is None or name == kind
    ]
    items = (sources[0] if kind else sa.union_all(*sources)).cte("pending")
    ordered = select(items).order_by(*_pending_order(items))
    page = _counted_page(ordered)
    return select(page).order_by(*_pending_order(page))


@lru_cache(maxsize=4)
def _badge_counts(*, owner: bool, agents: bool) -> sa.Select[tuple[int, int]]:
    def count(human: bool) -> sa.ScalarSelect[int]:
        query = _pending_source(human=human, owner=owner, agents=agents)
        return query.with_only_columns(func.count()).scalar_subquery()

    return select(count(True), count(False))


def _pending_item(row: sa.RowMapping) -> PendingHumanItem | PendingAttentionItem:
    if row["interaction_id"] is None:
        return PendingAttentionItem(
            schedule_id=row["schedule_id"], schedule_name=row["name"],
            reason=row["reason"] or "ATTENTION_REQUIRED", action="修复依赖后恢复任务",
        )
    return PendingHumanItem(
        interaction_id=row["interaction_id"], execution_id=row["execution_id"],
        schedule_id=row["schedule_id"], schedule_name=row["name"],
        question=row["question"], deadline_at=row["deadline_at"], input_schema=row["input_schema"] or None,
    )


def _latest_fire(
    schedule_id: sa.ColumnElement[uuid.UUID] | InstrumentedAttribute[uuid.UUID],
    tenant_id: str | sa.BindParameter[str],
) -> LateralFromClause:
    """按本页的计划 ID 查最近一次触发，复用 uq_schedule_fire_occurrence。"""
    latest = (
        select(
            ScheduleFire.id.label("fire_id"), ScheduleFire.scheduled_at,
            ScheduleFire.status.label("fire_status"), ScheduleFire.execution_id,
            ScheduleFire.missed_count, ScheduleFire.dst_resolution,
        )
        .where(
            ScheduleFire.tenant_id == tenant_id,
            ScheduleFire.schedule_id == schedule_id,
            ScheduleFire.is_deleted.is_(False),
        )
        .correlate_except(ScheduleFire)
        .order_by(ScheduleFire.scheduled_at.desc())
        .limit(1)
        .subquery()
    )
    return _with_execution_status(latest, tenant_id).lateral("latest_fire")


def _with_execution_status(
    fires: sa.Subquery, tenant_id: str | sa.BindParameter[str],
) -> sa.Select[tuple[object, ...]]:
    return select(fires, TaskExecution.status.label("execution_status")).outerjoin(
        TaskExecution, sa.and_(
            TaskExecution.id == fires.c.execution_id,
            TaskExecution.tenant_id == tenant_id,
            TaskExecution.is_deleted.is_(False),
        )
    )


@lru_cache(maxsize=1)
def _fire_page() -> sa.Select[tuple[object, ...]]:
    """计数时同步取最早保留时刻，仅本页关联执行。清理边界用同一语句的数据库时间。"""
    tenant: sa.BindParameter[str] = sa.bindparam("tenant")
    ordered = (
        select(
            ScheduleFire.id.label("fire_id"), ScheduleFire.scheduled_at, ScheduleFire.status,
            ScheduleFire.skip_reason, ScheduleFire.missed_count, ScheduleFire.dst_resolution,
            ScheduleFire.admission_error_code, ScheduleFire.execution_id,
        )
        .where(
            ScheduleFire.tenant_id == tenant,
            ScheduleFire.schedule_id == sa.bindparam("schedule"),
            ScheduleFire.is_deleted.is_(False),
        )
        .order_by(ScheduleFire.scheduled_at.desc(), ScheduleFire.id)
    )
    page = _counted_page(
        ordered, func.min(ScheduleFire.scheduled_at).label("oldest"),
        func.statement_timestamp().label("now"),
    )
    return _with_execution_status(page, tenant).order_by(page.c.scheduled_at.desc(), page.c.fire_id)


def _fire_item(row: sa.RowMapping, fact: ExecutionRunFacts | None) -> FireItem:
    return FireItem(
        result_status=fact.result_status if fact else None,
        delivery_summary=fact.delivery_summary if fact else None,
        fire_id=row["fire_id"],
        scheduled_at=row["scheduled_at"],
        status=row["status"],
        skip_reason=row["skip_reason"],
        missed_count=row["missed_count"],
        dst_resolution=row["dst_resolution"],
        admission_error_code=row["admission_error_code"],
        execution_id=row["execution_id"],
        execution_status=TaskStatus(row["execution_status"]) if row["execution_status"] else None,
        duration_ms=_duration_ms(row["scheduled_at"], fact),
        artifact_count=fact.artifact_count if fact else 0,
    )


@lru_cache(maxsize=32)
def _schedule_page(
    *, owner: bool, agents: bool, agent: bool, status: bool, mode: bool
) -> sa.Select[tuple[object, ...]]:
    """仅复用五个筛选开关对应的 SQL 结构。所有请求值都在执行时绑定。"""
    tenant: sa.BindParameter[str] = sa.bindparam("tenant")
    query = visible_schedules(
        tenant, sa.bindparam("owner") if owner else None,
        sa.bindparam("agents", expanding=True) if agents else None,
    )
    if agent:
        query = query.where(TaskSchedule.agent_id == sa.bindparam("agent"))
    if status:
        query = query.where(TaskSchedule.status == sa.bindparam("status"))
    if mode:
        query = query.where(TaskScheduleRevision.mode == sa.bindparam("mode"))
    ordered = query.with_only_columns(
        TaskSchedule.id.label("schedule_id"), TaskSchedule.update_time, TaskSchedule.agent_id,
        TaskSchedule.owner_user_id, TaskSchedule.name, TaskSchedule.status, TaskSchedule.config_version,
        TaskSchedule.next_fire_at, TaskScheduleRevision.mode, TaskScheduleRevision.timezone,
    ).order_by(TaskSchedule.update_time.desc(), TaskSchedule.id)
    window = _counted_page(ordered)
    latest = _latest_fire(window.c.schedule_id, tenant)
    return (
        select(window, latest)
        .outerjoin(latest, sa.true())
        .order_by(window.c.update_time.desc(), window.c.schedule_id)
    )


def _list_item(
    row: sa.RowMapping,
    last_fire: LastFireSummary | None,
    pending_human: bool,
) -> ScheduleListItem:
    return ScheduleListItem(
        schedule_id=row["schedule_id"],
        agent_id=row["agent_id"],
        actor_user_id=row["owner_user_id"],
        name=row["name"],
        mode=ScheduleMode(row["mode"]),
        status=ScheduleStatus(row["status"]),
        timezone=row["timezone"],
        config_version=row["config_version"],
        next_fire_at=row["next_fire_at"],
        last_fire=last_fire,
        needs_attention=row["status"] == ScheduleStatus.NEEDS_ATTENTION.value,
        pending_human=pending_human,
    )


class ScheduleReadService:
    """读面查询集合；每个方法自我限定在调用方给出的可见范围内。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_page(
        self,
        *,
        tenant_id: str,
        owner_user_id: uuid.UUID | None = None,
        agent_ids: Sequence[uuid.UUID] | None = None,
        agent_id: uuid.UUID | None = None,
        status: ScheduleStatus | None = None,
        mode: ScheduleMode | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[ScheduleListItem], int]:
        if agent_ids is not None and not agent_ids:
            return [], 0
        statement = _schedule_page(
            owner=owner_user_id is not None, agents=agent_ids is not None,
            agent=agent_id is not None, status=status is not None, mode=mode is not None,
        )
        params = {
            "tenant": tenant_id, "owner": owner_user_id, "agents": agent_ids, "agent": agent_id,
            "status": status, "mode": mode, "size": page_size, "offset": (page - 1) * page_size,
        }
        rows = (await self._session.execute(statement, params)).mappings().all()
        total = rows[0]["total"]
        if rows[0]["schedule_id"] is None:
            return [], total
        fires = await self._fire_summaries(tenant_id, rows)
        waiting = await self._pending_human_schedule_ids([r["schedule_id"] for r in rows], tenant_id)
        return [
            _list_item(row, fires.get(row["schedule_id"]), row["schedule_id"] in waiting)
            for row in rows
        ], total

    async def _final_messages(
        self, tenant_id: str, ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, list[dict[str, object]]]:
        rows = await self._session.execute(
            sa.text(FINAL_MESSAGES_SQL),
            {"tenant_id": tenant_id, "execution_ids": ids},
        )
        grouped: dict[uuid.UUID, list[dict[str, object]]] = {}
        for row in rows.mappings():
            grouped.setdefault(row["id"], []).append(dict(row))
        return grouped

    async def execution_facts(self, execution: TaskExecution) -> ExecutionRunFacts:
        rows = await self._final_messages(execution.tenant_id, [execution.id])
        return _run_facts(rows[execution.id])

    async def _execution_run_facts(
        self, *, tenant_id: str, execution_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, ExecutionRunFacts]:
        """按页批读执行、消息和当次产物。"""
        if not execution_ids:
            return {}
        messages = await self._final_messages(tenant_id, tuple(dict.fromkeys(execution_ids)))
        return {key: _run_facts(rows) for key, rows in messages.items()}

    async def _last_fires(
        self, schedule_ids: Sequence[uuid.UUID], *, tenant_id: str
    ) -> dict[uuid.UUID, LastFireSummary]:
        if not schedule_ids:
            return {}
        latest = _latest_fire(TaskSchedule.id, tenant_id)
        stmt = (
            select(TaskSchedule.id.label("schedule_id"), latest)
            .outerjoin(latest, sa.true())
            .where(
                TaskSchedule.id.in_(schedule_ids),
                TaskSchedule.tenant_id == tenant_id,
                TaskSchedule.is_deleted.is_(False),
            )
        )
        rows = (await self._session.execute(stmt)).mappings().all()
        return await self._fire_summaries(tenant_id, rows)

    async def _fire_summaries(
        self, tenant_id: str, rows: Sequence[sa.RowMapping]
    ) -> dict[uuid.UUID, LastFireSummary]:
        facts = await self._execution_run_facts(
            tenant_id=tenant_id,
            execution_ids=[row["execution_id"] for row in rows if row["execution_id"] is not None],
        )
        result: dict[uuid.UUID, LastFireSummary] = {}
        for row in rows:
            if row["fire_id"] is None:
                continue
            execution_id = row["execution_id"]
            fact = facts.get(execution_id) if execution_id else None
            execution_status = row["execution_status"]
            dst_resolution = row["dst_resolution"]
            result[row["schedule_id"]] = LastFireSummary(
                scheduled_at=row["scheduled_at"],
                status=FireStatus(row["fire_status"]),
                execution_status=TaskStatus(execution_status) if execution_status else None,
                missed_count=row["missed_count"],
                dst_resolution=DstResolution(dst_resolution) if dst_resolution else None,
                execution_id=execution_id,
                duration_ms=_duration_ms(row["scheduled_at"], fact),
                artifact_count=fact.artifact_count if fact else 0,
            )
        return result

    async def _pending_human_schedule_ids(
        self, schedule_ids: Sequence[uuid.UUID], tenant_id: str
    ) -> set[uuid.UUID]:
        if not schedule_ids:
            return set()
        rows = await self._session.scalars(
            select(TaskExecution.schedule_id)
            .join(TaskHumanInteraction, TaskHumanInteraction.execution_id == TaskExecution.id)
            .where(
                TaskExecution.schedule_id.in_(schedule_ids),
                TaskExecution.tenant_id == tenant_id,
                TaskExecution.is_deleted.is_(False),
                TaskHumanInteraction.tenant_id == tenant_id,
                TaskHumanInteraction.status == "OPEN",
                TaskHumanInteraction.is_deleted.is_(False),
            )
        )
        return {row for row in rows.all() if row is not None}

    async def _destination(
        self, schedule: TaskSchedule, revision: TaskScheduleRevision
    ) -> ScheduleDestination:
        if revision.delivery_intent == "NONE":
            return ScheduleDestination(kind="NONE")
        route = await self._session.scalar(select(DeliveryRoute).where(
            DeliveryRoute.tenant_id == schedule.tenant_id,
            DeliveryRoute.platform_user_id == schedule.owner_user_id,
            DeliveryRoute.id == revision.delivery_route_id,
            DeliveryRoute.is_deleted.is_(False),
        ))
        if route is None:
            return ScheduleDestination(kind="OTHER")
        return await destination_for(
            self._session, schedule.tenant_id, schedule.owner_user_id, schedule.agent_id,
            DeliveryRouteInput.model_validate(route.route_json),
        )

    async def detail(self, *, schedule: TaskSchedule, revision: TaskScheduleRevision) -> ScheduleDetail:
        last = (await self._last_fires([schedule.id], tenant_id=schedule.tenant_id)).get(schedule.id)
        waiting = await self._pending_human_schedule_ids([schedule.id], schedule.tenant_id)
        payload = parse_schedule_payload(revision.payload_json)
        mode = ScheduleMode(revision.mode)
        return ScheduleDetail(
            destination=await self._destination(schedule, revision),
            schedule_id=schedule.id,
            agent_id=schedule.agent_id,
            actor_user_id=schedule.owner_user_id,
            name=schedule.name,
            mode=mode,
            status=ScheduleStatus(schedule.status),
            timezone=revision.timezone,
            config_version=schedule.config_version,
            next_fire_at=schedule.next_fire_at,
            last_fire=last,
            needs_attention=schedule.status == ScheduleStatus.NEEDS_ATTENTION.value,
            pending_human=schedule.id in waiting,
            revision_no=revision.revision_no,
            instruction=revision.instruction_raw,
            normalized_goal=revision.normalized_goal,
            context=_context(revision.context_json or {}),
            payload=payload,
            session_target=SessionTarget(revision.session_target),
            dependencies=_dependencies(payload),
            delivery_intent=DeliveryIntent(revision.delivery_intent),
            tools_allow=_tools_allow(revision.tools_policy_json or {}),
            budget_source=_budget_source(payload),
            policy=SchedulePolicy.model_validate(revision.schedule_policy or {}),
            budget=None,
            memory_mode=(
                MemoryMode.READ_ONLY if isinstance(payload, AgentTurnPayload) else None
            ),
            end_reason=ScheduleEndReason(schedule.end_reason) if schedule.end_reason else None,
            attention_reason=schedule.attention_reason,
        )

    async def fire_history(
        self,
        *,
        tenant_id: str,
        schedule_id: uuid.UUID,
        timezone: str,
        page: int = 1,
        page_size: int = 20,
        window: HistoryWindow | None = None,
    ) -> FireHistoryPage:
        params = {
            "tenant": tenant_id, "schedule": schedule_id,
            "size": page_size, "offset": (page - 1) * page_size,
        }
        rows = (await self._session.execute(_fire_page(), params)).mappings().all()
        first = rows[0]
        facts = await self._execution_run_facts(
            tenant_id=tenant_id,
            execution_ids=[r["execution_id"] for r in rows if r["execution_id"] is not None],
        )
        items = [
            _fire_item(row, facts.get(row["execution_id"])) for row in rows if row["fire_id"] is not None
        ]
        return FireHistoryPage(
            items=items,
            dst_events=await self._dst_events(
                tenant_id=tenant_id, schedule_id=schedule_id, page_items=items, timezone=timezone
            ),
            page=page,
            page_size=page_size,
            total=first["total"],
            retention=window.retention(first["now"], first["oldest"]) if window else None,
        )

    async def _dst_events(
        self,
        *,
        tenant_id: str,
        schedule_id: uuid.UUID,
        page_items: Sequence[FireItem],
        timezone: str,
    ) -> list[DstEvent]:
        if not page_items:
            return []
        newest = max(item.scheduled_at for item in page_items)
        oldest = min(item.scheduled_at for item in page_items)
        rows = (
            await self._session.execute(
                select(TaskEvent.id, TaskEvent.event_type, TaskEvent.payload_json, TaskEvent.occurred_at)
                .where(
                    TaskEvent.tenant_id == tenant_id,
                    TaskEvent.entity_type == "SCHEDULE",
                    TaskEvent.entity_id == schedule_id,
                    TaskEvent.event_type.in_(DST_EVENT_TYPES),
                    TaskEvent.occurred_at >= oldest,
                    TaskEvent.occurred_at <= newest,
                    TaskEvent.is_deleted.is_(False),
                )
                .order_by(TaskEvent.occurred_at.desc(), TaskEvent.seq.desc())
            )
        ).all()
        events: list[DstEvent] = []
        for row in rows:
            payload = dict(row.payload_json or {})
            events.append(
                DstEvent(
                    event_id=row.id,
                    event_type=DstEventType(row.event_type),
                    local_date=str(payload.get("local_date") or ""),
                    local_time=str(payload.get("local_time") or ""),
                    timezone=timezone,
                    occurred_at=row.occurred_at,
                )
            )
        return events

    async def execution_detail(
        self,
        *,
        execution: TaskExecution,
        children_page: int = 1,
        children_page_size: int = 20,
    ) -> ExecutionDetail:
        """Execution 详情：等待载荷只在 `WAITING_EXTERNAL` 时可见（其余状态是内部事实）。"""
        waiting = execution.status == TaskStatus.WAITING_EXTERNAL.value
        counts = _result_counts(execution.result_json)
        if (
            _task_type(execution.task_type) is TaskType.BATCH
            and execution.status
            in {
                TaskStatus.COMPLETED.value,
                TaskStatus.FAILED.value,
                TaskStatus.CANCELLED.value,
            }
        ):
            counts = await self._child_status_counts(execution) or counts
        result_artifacts, artifact_total = await self._artifacts_with_children(execution)
        facts = await self.execution_facts(execution)
        return ExecutionDetail(
            result_status=facts.result_status,
            delivery_summary=facts.delivery_summary,
            execution_id=execution.id,
            agent_id=execution.agent_id,
            task_type=_task_type(execution.task_type),
            skill_name=_skill_name(execution),
            parent_id=execution.parent_id,
            item_key=execution.item_key,
            status=TaskStatus(execution.status),
            wait_kind=WaitKind(execution.wait_kind) if waiting and execution.wait_kind else None,
            wait_payload=dict(execution.wait_payload_json or {}) if waiting else None,
            result=dict(execution.result_json) if execution.result_json is not None else None,
            result_artifacts=result_artifacts,
            artifact_total=artifact_total,
            counts=counts,
            partial_failure=_partial_failure(execution, counts),
            children=await self._children_page(
                execution, page=children_page, page_size=children_page_size
            ),
            error_code=execution.error_code,
            error_message=execution.error_message,
            failure_class=(
                FailureClass(execution.failure_class) if execution.failure_class else None
            ),
            started_at=execution.started_at,
            finished_at=execution.finished_at,
            snapshot_schema_version=execution.execution_snapshot_schema_version,
            snapshot_bytes=execution.snapshot_bytes,
        )

    async def _children_page(
        self, execution: TaskExecution, *, page: int, page_size: int
    ) -> TaskChildPage:
        conditions = (
            TaskExecution.parent_id == execution.id,
            TaskExecution.tenant_id == execution.tenant_id,
            TaskExecution.is_deleted.is_(False),
        )
        total = int(
            await self._session.scalar(
                select(func.count()).select_from(TaskExecution).where(*conditions)
            )
            or 0
        )
        rows = (
            await self._session.scalars(
                select(TaskExecution)
                .where(*conditions)
                .order_by(TaskExecution.create_time.asc(), TaskExecution.id)
                .limit(page_size)
                .offset((page - 1) * page_size)
            )
        ).all()
        counts = await self._child_artifact_counts(execution, [row.id for row in rows])
        return TaskChildPage(
            items=[
                TaskChildItem(
                    task_id=row.id,
                    item_key=row.item_key,
                    label=_child_label(row),
                    status=TaskStatus(row.status),
                    error_code=row.error_code,
                    error_message_summary=_error_summary(row),
                    artifact_count=counts.get(row.id, 0),
                    started_at=row.started_at,
                    finished_at=row.finished_at,
                )
                for row in rows
            ],
            page=page,
            page_size=page_size,
            total=total,
        )

    async def _child_status_counts(
        self, execution: TaskExecution
    ) -> TaskResultCounts | None:
        """Terminal BATCH 的计数以子任务真实状态为准，不信任父任务可能缺失的 result_json。"""
        rows = (
            await self._session.execute(
                sa.select(TaskExecution.status, sa.func.count())
                .where(
                    TaskExecution.tenant_id == execution.tenant_id,
                    TaskExecution.parent_id == execution.id,
                    TaskExecution.is_deleted.is_(False),
                )
                .group_by(TaskExecution.status)
            )
        ).all()
        values = {str(status): int(count) for status, count in rows}
        total = sum(values.values())
        if total == 0:
            return None
        return TaskResultCounts(
            total=total,
            succeeded=values.get(TaskStatus.COMPLETED.value, 0),
            failed=values.get(TaskStatus.FAILED.value, 0),
            cancelled=values.get(TaskStatus.CANCELLED.value, 0),
        )

    async def _child_artifact_counts(
        self, execution: TaskExecution, child_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        if not child_ids:
            return {}
        rows = (
            await self._session.execute(
                sa.text(
                    "SELECT a.task_id, count(DISTINCT a.logical_file_id) AS n "
                    "FROM runtime.artifact a "
                    "JOIN task.task_execution e ON e.id = a.task_id "
                    "WHERE e.parent_id = :parent_id AND e.tenant_id = :tenant_id "
                    f"AND e.is_deleted = false AND {CURRENT_TASK_OUTPUT} "
                    "AND a.task_id IN :child_ids "
                    "GROUP BY a.task_id"
                ).bindparams(sa.bindparam("child_ids", expanding=True)),
                {
                    "parent_id": execution.id,
                    "tenant_id": execution.tenant_id,
                    "child_ids": tuple(child_ids),
                },
            )
        ).all()
        return {row.task_id: int(row.n) for row in rows}

    async def _artifact_deliveries(
        self, execution: TaskExecution, artifact_rows: Sequence[Any]
    ) -> dict[uuid.UUID, list[TaskArtifactDeliveryRef]]:
        """按产物聚合 push 状态：outbox（PENDING/FAILED）+ `message_delivery`（消息级权威）。

        `deliveries=[]` 只在没有 push 路由时出现；outbox 已请求但尚未受理时不能显示成
        “仅 Web”。`target_label` 只放安全通道标签，`target_key` 留给后端定位。
        """
        # 父任务可能没有自己的产物、只聚合子产物；outbox/message_delivery 仍记在父任务上。
        task_ids = {execution.id} | {
            row.task_id for row in artifact_rows if row.task_id is not None
        }
        facts: dict[tuple[uuid.UUID, str], TaskArtifactDeliveryRef] = {}
        outbox_rows = (
            await self._session.scalars(
                select(TaskMessageOutbox).where(
                    TaskMessageOutbox.tenant_id == execution.tenant_id,
                    TaskMessageOutbox.task_id.in_(task_ids),
                    TaskMessageOutbox.kind == "TASK_RESULT",
                    TaskMessageOutbox.message_key == sa.func.concat(
                        "execution:", sa.cast(TaskMessageOutbox.task_id, sa.Text), ":final"
                    ),
                    TaskMessageOutbox.is_deleted.is_(False),
                )
            )
        ).all()
        for row in outbox_rows:
            outbox_status = target_status(row.status)
            label = _target_label(row.route_json)
            for artifact_id in _payload_artifact_ids(row.payload_json):
                facts[(artifact_id, row.target_key)] = _delivery_ref(
                    target_key=row.target_key,
                    target_label=label,
                    status=outbox_status,
                    error_code=row.last_error_code,
                    retryable=row.status == OUTBOX_PENDING,
                )
        delivered_rows = (
            await self._session.execute(
                sa.text(
                    "SELECT target_key, route_json, payload_json, status, last_error_code, "
                    " fallback_url, delivery_result FROM runtime.message_delivery "
                    "WHERE tenant_id = :tenant_id AND owner_type = 'TASK' "
                    "AND owner_id IN :task_ids AND is_deleted = false AND kind = 'TASK_RESULT' "
                    "AND message_key = 'execution:' || owner_id::text || ':' || 'final'"
                ).bindparams(sa.bindparam("task_ids", expanding=True)),
                {"tenant_id": execution.tenant_id, "task_ids": tuple(task_ids)},
            )
        ).all()
        for delivered in delivered_rows:
            label = _target_label(delivered.route_json)
            artifact_ids = _payload_artifact_ids(delivered.payload_json)
            parts = _attachment_part_results(delivered.delivery_result, len(artifact_ids))
            fallback = target_status(delivered.status), delivered.last_error_code
            for index, artifact_id in enumerate(artifact_ids, start=1):
                status, error_code = parts.get(index, fallback)
                facts[(artifact_id, delivered.target_key)] = _delivery_ref(
                    target_key=delivered.target_key,
                    target_label=label,
                    status=status,
                    error_code=error_code,
                    retryable=status == "PENDING",
                    fallback_url=delivered.fallback_url,
                )
        grouped: dict[uuid.UUID, list[TaskArtifactDeliveryRef]] = {}
        for (artifact_id, _), ref in sorted(
            facts.items(), key=lambda item: (str(item[0][0]), item[0][1])
        ):
            grouped.setdefault(artifact_id, []).append(ref)
        return grouped

    async def _artifacts_with_children(
        self, execution: TaskExecution
    ) -> tuple[list[TaskArtifactRef], int]:
        rows = (
            await self._session.execute(
                sa.text(
                    "SELECT * FROM ("
                    "  SELECT DISTINCT ON (a.logical_file_id) "
                    "    a.id, a.media_type, a.size, a.checksum, a.metadata_json, a.task_id,"
                    "    a.logical_file_id, a.version, a.create_time "
                    "  FROM runtime.artifact a "
                    "  JOIN task.task_execution e ON e.id = a.task_id "
                    "  WHERE e.tenant_id = :tenant_id AND e.is_deleted = false "
                    "  AND (a.task_id = :execution_id OR e.parent_id = :execution_id) "
                    f"  AND {CURRENT_TASK_OUTPUT} "
                    "  ORDER BY a.logical_file_id, a.version DESC"
                    ") latest ORDER BY latest.create_time DESC, latest.id"
                ),
                {"execution_id": execution.id, "tenant_id": execution.tenant_id},
            )
        ).all()
        deliveries = await self._artifact_deliveries(execution, rows)
        seen: set[uuid.UUID] = set()
        artifacts: list[TaskArtifactRef] = []
        for row in rows:
            if row.id in seen:
                continue
            seen.add(row.id)
            metadata = dict(row.metadata_json or {})
            artifacts.append(
                TaskArtifactRef(
                    artifact_id=row.id,
                    name=str(metadata.get("filename") or row.id),
                    media_type=row.media_type,
                    size=row.size,
                    checksum=row.checksum,
                    version=str(row.version),
                    deliveries=deliveries.get(row.id, []),
                )
            )
        # `artifact_total` is the number of logical files, not versions.
        total = int(
            await self._session.scalar(
                sa.text(
                    "SELECT count(DISTINCT a.logical_file_id) FROM runtime.artifact a "
                    "JOIN task.task_execution e ON e.id = a.task_id "
                    "WHERE e.tenant_id = :tenant_id AND e.is_deleted = false "
                    "AND (a.task_id = :execution_id OR e.parent_id = :execution_id) "
                    f"AND {CURRENT_TASK_OUTPUT}"
                ),
                {"execution_id": execution.id, "tenant_id": execution.tenant_id},
            )
            or 0
        )
        return artifacts[:100], total

    async def pending_page(
        self,
        *,
        tenant_id: str,
        owner_user_id: uuid.UUID | None = None,
        agent_ids: Sequence[uuid.UUID] | None = None,
        kind: Literal["HUMAN", "NEEDS_ATTENTION"] | None = None,
        route: DeliveryRouteScope | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> PendingPage:
        """按种类、计划、截止时间、交互 ID 排序。来源仅收窄 HUMAN。"""
        stmt = _pending_page(
            kind=kind, owner=owner_user_id is not None, agents=agent_ids is not None, route=route is not None,
        )
        params: dict[str, object] = {
            "tenant": tenant_id, "owner": owner_user_id, "agents": agent_ids,
            "size": page_size, "offset": (page - 1) * page_size,
        }
        if route:
            params.update(
                channel=route.channel, bot=route.bot_id,
                external_user=route.external_user_id, conversation=route.external_conversation_id,
            )
        rows = (await self._session.execute(stmt, params)).mappings().all()
        return PendingPage(
            items=[_pending_item(row) for row in rows if row["schedule_id"] is not None],
            page=page, page_size=page_size, total=rows[0]["total"],
        )

    async def badges(
        self,
        *,
        tenant_id: str,
        owner_user_id: uuid.UUID | None = None,
        agent_ids: Sequence[uuid.UUID] | None = None,
    ) -> TaskCenterBadges:
        stmt = _badge_counts(owner=owner_user_id is not None, agents=agent_ids is not None)
        params = {"tenant": tenant_id, "owner": owner_user_id, "agents": agent_ids}
        human, attention = (await self._session.execute(stmt, params)).one()
        return TaskCenterBadges(pending_human=human, needs_attention=attention)

    async def timeout_warning(self, *, execution_id: uuid.UUID) -> datetime | None:
        """派发侧用的最小事实：该执行当前 OPEN 交互的截止时间（不存在即 None）。"""
        return cast(
            datetime | None,
            await self._session.scalar(
                select(TaskHumanInteraction.deadline_at).where(
                    TaskHumanInteraction.execution_id == execution_id,
                    TaskHumanInteraction.status == "OPEN",
                )
            ),
        )

    async def delivery_status(self, *, execution_id: uuid.UUID) -> str | None:
        return cast(
            str | None,
            await self._session.scalar(
                select(TaskDelivery.status)
                .where(
                    TaskDelivery.execution_id == execution_id,
                    TaskDelivery.is_deleted.is_(False),
                )
                .order_by(TaskDelivery.create_time.desc())
                .limit(1)
            ),
        )
