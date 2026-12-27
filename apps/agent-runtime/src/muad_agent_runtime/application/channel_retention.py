"""Webchat 保留与清理：历史、流增量、通知与暂存上传（design §3.3/§3.6/§3.7；TASK-069）。

**四类数据各有自己的保留策略**，共用一条清理边界（每次清理开始时取一次平台设置）：

- **流增量重放数据**（`webchat.stream_replay_retention_hours`）：候选是 `stream_type IS NOT NULL`
  且超期的 canonical 行（**排除权威发布事实**，见下）；**保护**活跃 Run 的重放数据与在飞 job
  输入边界内的事件。
- **可见聊天历史**（`webchat.history_retention_days`，**0 = 不按时间删除**）：候选是被**最新摘要
  覆盖**的旧 `USER_MESSAGE`/`ASSISTANT_MESSAGE`；**保护**唯一摘要、摘要之后的重建必需事件、
  活跃 Run/job 引用。
- **通知收件箱**（`webchat.notification_retention_days`）：候选是超期且回执为终态的
  `channel_notification` 行；**保护**仍待投递（`PENDING`/`DELIVERING`）/待核实（`UNKNOWN`）的
  回执与 feed 水位。
- **暂存上传**（`webchat.upload_staging_ttl_sec`，即行的 `expires_at`）：候选是超期且未归属的
  `channel_upload` 行；**保护**仍被在飞 Run 引用的登记与宽限期内的文件。

为什么"清理边界取设置"而不是随 Run 冻结：清理不是 Run。设置变更只影响**下一次清理**（§3.7 的
"下一次清理"生效标记），已受理数据不因保留期变短而失效。

**保护是三个不同的事实，不能合并**：

- **活跃引用**：`runtime.artifact.metadata_json->>'upload_id'` 指向的登记仍被非终态 Run 的制品
  引用 ⇒ 不删；事件的 `run_id` 仍是非终态 Run ⇒ 不删；记忆提炼 job（`PENDING`/`RUNNING`/`RETRY`）
  的 `through_seq` 覆盖的事件/消息是它的输入 ⇒ 不删。
- **唯一上下文来源**：模型摘要（`CONTEXT_SUMMARY`）是压缩后重建的权威前缀，**永不进入候选**；
  只有被最新摘要 `covers_up_to_seq` 覆盖的旧可见消息才不是唯一来源，才可回收。
- **权威发布事实**：`ARTIFACT_CREATED`（`stream_type = "artifact.created"`）虽带 `stream_type`，
  却是历史读取渲染附件的**唯一来源**（`publication.py`："实时投影与历史读取都读这一份"），
  与摘要同属权威历史，**永不进入流增量候选**——否则附件发布行被当过期重放数据回收后，
  历史里那条消息只剩正文、附件凭空消失。
- **孤儿宽限**：暂存文件的 `st_mtime` 在宽限期内视为"写入仍在进行"⇒ 本轮不动（与 Console
  产物清理同一口径：宽限期看文件、保留期看行）。

**软删而不是物理删**：canonical 行与通知行都留 tombstone（`is_deleted=true`）。会话 `last_seq`
与 feed `last_seq` 因此不会回退、`(conversation_id, seq)` 与 `(tenant_id, delivery_key)` 的完整
唯一也不会被释放——被回收的行不可能被"重新分配"成另一个事实。清理后更早的游标由
`EventTailHub.check_cursor` 显式报 `CURSOR_EXPIRED`（含最早可用水位），不静默夹取。

**循环独立**：本模块只做"取一次设置 → 有界批量清理 → 可对账报告"，不碰请求路径、不发网络请求、
不持有长事务；装配根（TASK-096）按独立维护循环调用 `run_retention_sweep`。

**租户谓词**：`tenant_id=None` 是本部署库的全部租户（运维口径，与 Console 产物清理同一默认）；
按租户维护/验收必须能只碰一个租户——一条没有租户谓词的破坏性命令在共享库上没法安全执行
（本参数是写集成验收时被逼出来的，与 Console `cleanup-artifacts --tenant` 同因）。
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Awaitable, Callable, Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from muad_artifact_store import NfsArtifactStore
from muad_artifact_store.webchat_staging import (
    STAGING_KEY_PREFIX,
    WRITING,
    UploadPublication,
    lock_pending,
    pending_root,
    run_staging_io,
)
from muad_contracts.platform_settings import parse_platform_settings
from muad_logging import get_logger
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db_clock import database_now
from ..infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    ChannelNotification,
    ChannelUpload,
    MemoryConsolidationJob,
    RunRecord,
)
from ..metrics import (
    WEBCHAT_RETENTION_METRIC,
    WEBCHAT_RETENTION_REMOVED_METRIC,
    record_counter,
    record_outcome,
)
from .attachments.outbound_locks import output_artifact_lock_identity
from .channel_notifications import invalidate_after_commit
from .context_events import CONTEXT_SUMMARY_EVENT
from .dispatch_history import TOOL_EVENTS, dispatch_start, read_writes

logger = get_logger(__name__)

#: 单轮清理的候选上界：清理是破坏性维护动作，有界前进才可中断、可对账。
RETENTION_BATCH_SIZE = 200
#: 暂存文件的孤儿宽限期：文件 mtime 新于 `now - grace` 即视为写入仍在进行。
STAGING_GRACE_SECONDS = 3600.0
#: 可见消息事件词表（历史保留的唯一候选类；摘要与流增量都不在其中）。
VISIBLE_MESSAGE_EVENT_TYPES: tuple[str, ...] = ("USER_MESSAGE", "ASSISTANT_MESSAGE")
#: 带 `stream_type` 却同时是**权威历史事实**的事件：发布事件是历史读取渲染附件的唯一来源
#: （`publication.py` 的"发布事实唯一"），不是可再生的流增量，流增量清理**永不触碰**它们。
#: 否则附件发布行会被当作过期的重放数据软删，历史里那条消息就只剩正文、附件凭空消失。
PUBLISHED_FACT_EVENT_TYPES: tuple[str, ...] = ("ARTIFACT_CREATED",)
#: 非终态 Run 状态：它们的重放数据与可见历史都还"被引用"。
ACTIVE_RUN_STATUSES: tuple[str, ...] = ("CREATED", "RUNNING", "WAITING_TOOL", "WAITING_INPUT")
#: 未结束的记忆提炼 job 状态：其输入边界（`through_seq`）内的事件/消息不得先淘汰。
INFLIGHT_JOB_STATUSES: tuple[str, ...] = ("PENDING", "RUNNING", "RETRY")
#: 终态投递回执：只有它们超期后可隐藏；`PENDING`/`DELIVERING`/`UNKNOWN` 一律保留。
FINAL_DELIVERY_STATES: tuple[str, ...] = ("DELIVERED", "NOT_REQUIRED")

#: 暂存清理的动作词表（也是报告行的行首标记，便于运维对账）。
ACTION_STAGING_REMOVED = "REMOVED"
ACTION_STAGING_ACTIVE_REFERENCE = "SKIPPED_ACTIVE_REFERENCE"
ACTION_STAGING_GRACE = "SKIPPED_WITHIN_GRACE"
ACTION_STAGING_PENDING = "SKIPPED_PENDING"


type _Position = tuple[str, datetime, uuid.UUID]
type _StreamEvent = tuple[uuid.UUID, str, datetime, uuid.UUID | None, str | None, bool | None]


def _pending_names(root: Path) -> Generator[str, None, None]:
    with os.scandir(root) as entries:
        yield from (entry.name for entry in entries)


@dataclass(slots=True)
class RetentionCursor:
    """每个租户的维护循环持有，游标丢失只会重新检查，不能作为可删除的依据。"""

    events: _Position | None = None
    uploads: _Position | None = None
    _root: Path | None = None
    _entries: Generator[str, None, None] | None = None

    def close(self) -> None:
        if self._entries is not None:
            self._entries.close()
            self._entries = None

    def names(self, root: Path) -> Iterator[str]:
        if root != self._root:
            self.close()
            self._root = root
        if self._entries is None:
            self._entries = _pending_names(root)
        for _ in range(RETENTION_BATCH_SIZE):
            name = next(self._entries, None)
            if name is None:
                self._entries = None
                return
            yield name


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """一次清理边界的保留期（来源是 contracts 的 typed 平台设置，不在此重述默认值）。"""

    stream_replay_retention_hours: int
    notification_retention_days: int
    history_retention_days: int
    #: Task 产物跟随**执行**保留期（scheduled-task-v2 §3.5.11）：清理边界与设置分组同源。
    task_execution_history_days: int

    def __post_init__(self) -> None:
        for name in (
            "stream_replay_retention_hours",
            "notification_retention_days",
            "task_execution_history_days",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if isinstance(self.history_retention_days, bool) or self.history_retention_days < 0:
            raise ValueError("history_retention_days must be a non-negative integer")


def retention_policy_from_settings(settings: Mapping[str, Any] | None) -> RetentionPolicy:
    """平台设置快照 → 保留策略；缺省分组回落 schema 默认（唯一来源在 contracts）。

    坏值/未知键由 `parse_platform_settings` 显式失败——**不静默回落默认值**（RULE-06）。
    """
    parsed = parse_platform_settings(settings)
    webchat = parsed.webchat
    return RetentionPolicy(
        stream_replay_retention_hours=webchat.stream_replay_retention_hours,
        notification_retention_days=webchat.notification_retention_days,
        history_retention_days=webchat.history_retention_days,
        task_execution_history_days=parsed.schedule.max_execution_history_days,
    )


@dataclass(frozen=True, slots=True)
class StagingCleanupAction:
    """一条可对账的暂存清理动作（运维核对的是"哪份字节被删/被保护、为什么"）。"""

    action: str
    upload_id: uuid.UUID | None
    storage_key: str
    detail: str = ""

    def line(self) -> str:
        suffix = f" {self.detail}" if self.detail else ""
        return f"{self.action} upload_id={self.upload_id} key={self.storage_key}{suffix}"


@dataclass(frozen=True, slots=True)
class StagingCleanupReport:
    actions: tuple[StagingCleanupAction, ...]

    def count(self, action: str) -> int:
        return sum(1 for item in self.actions if item.action == action)

    @property
    def removed(self) -> int:
        return self.count(ACTION_STAGING_REMOVED)

    @property
    def skipped_active_reference(self) -> int:
        return self.count(ACTION_STAGING_ACTIVE_REFERENCE)

    @property
    def skipped_grace(self) -> int:
        return self.count(ACTION_STAGING_GRACE)

    def lines(self) -> list[str]:
        return [item.line() for item in self.actions]


@dataclass(frozen=True, slots=True)
class RetentionReport:
    """一次完整清理扫描的结果（可对账；不含任何内部载荷或存储键以外的内容）。"""

    stream_replay_removed: int
    history_removed: int
    notifications_removed: int
    staging: StagingCleanupReport

    @property
    def staging_removed(self) -> int:
        return self.staging.removed

    def summary(self) -> str:
        return (
            f"webchat-retention: stream_replay_removed={self.stream_replay_removed} "
            f"history_removed={self.history_removed} "
            f"notifications_removed={self.notifications_removed} "
            f"staging_removed={self.staging_removed} "
            f"staging_skipped_active_reference={self.staging.skipped_active_reference} "
            f"staging_skipped_grace={self.staging.skipped_grace}"
        )


def _require_batch_size(batch_size: int) -> None:
    if isinstance(batch_size, bool) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")


def _require_grace_seconds(grace_seconds: float) -> None:
    if isinstance(grace_seconds, bool) or grace_seconds < 0:
        raise ValueError("grace_seconds must be a non-negative number")


def _active_run_reference() -> Any:
    """关联子查询：本行所属 Run 是否仍是**非终态**（"尚被活跃引用"）。"""
    return (
        sa.select(sa.literal(1))
        .select_from(RunRecord)
        .where(
            RunRecord.id == CanonicalEvent.run_id,
            RunRecord.tenant_id == CanonicalEvent.tenant_id,
            RunRecord.conversation_id == CanonicalEvent.conversation_id,
            ((RunRecord.is_deleted) == sa.false()),
            RunRecord.status.in_(ACTIVE_RUN_STATUSES),
        )
    )


def _inflight_job_reference() -> Any:
    """关联子查询：本行是否落在某个**未结束**提炼 job 的输入边界内（`through_seq`）。"""
    return (
        sa.select(sa.literal(1))
        .select_from(MemoryConsolidationJob)
        .where(
            MemoryConsolidationJob.tenant_id == CanonicalEvent.tenant_id,
            MemoryConsolidationJob.conversation_id == CanonicalEvent.conversation_id,
            MemoryConsolidationJob.status.in_(INFLIGHT_JOB_STATUSES),
            MemoryConsolidationJob.through_seq >= CanonicalEvent.seq,
        )
    )


def _covered_by_latest_summary() -> Any:
    """`seq <= 最新摘要 covers_up_to_seq`：只有被摘要覆盖的旧消息才不是唯一上下文来源。

    取 `max(covers_up_to_seq)`（而不是"按 seq 取最大摘要再读它的覆盖值"）：覆盖值随 seq 单调，
    两者等价，单次查询即可；`jsonb_typeof = 'number'` 让坏形状的载荷不参与（不因一条历史脏数据
    让整轮清理失败），没有可用摘要时 `coalesce` 成 0——等于"什么都不覆盖"。
    """
    summary = sa.orm.aliased(CanonicalEvent, name="latest_summary")
    cover = summary.payload_json["covers_up_to_seq"]
    latest_cover = (
        sa.select(sa.func.max(sa.cast(cover.astext, sa.BigInteger())))
        .where(
            summary.tenant_id == CanonicalEvent.tenant_id,
            summary.conversation_id == CanonicalEvent.conversation_id,
            summary.event_type == CONTEXT_SUMMARY_EVENT,
            ((summary.is_deleted) == sa.false()),
            sa.func.jsonb_typeof(cover) == "number",
        )
        .scalar_subquery()
    )
    return CanonicalEvent.seq <= sa.func.coalesce(latest_cover, 0)


async def _soft_delete_events(
    session: AsyncSession, *, ids: Sequence[uuid.UUID], now: datetime
) -> int:
    if not ids:
        return 0
    await session.execute(
        sa.update(CanonicalEvent)
        .where(CanonicalEvent.id.in_(list(ids)))
        .values(is_deleted=True, update_time=now)
    )
    await session.flush()
    return len(ids)


def _tenant_scope(column: Any, tenant_id: str | None) -> tuple[Any, ...]:
    """租户谓词：`None` = 本部署库的全部租户（运维口径，与 Console 产物清理同口径）。

    按租户拆部署时（§3.7）每实例只有本租户的行；共享库上按租户维护/验收必须能只碰一个租户——
    一条没有租户谓词的破坏性命令在共享库上无法安全执行。
    """
    return () if tenant_id is None else (column == tenant_id,)


def _stream_page(
    tenant_id: str | None, cutoff: datetime, after: _Position | None,
) -> sa.Select[_StreamEvent]:
    """锁定同一快照内页首至页尾的可回收行，按索引范围读取，避免逐键回表查锁。"""
    event = CanonicalEvent
    position = (event.tenant_id, event.create_time, event.id)
    window = sa.select(*position).where(
        event.is_deleted == sa.false(), event.stream_type.is_not(None),
        event.event_type.not_in(PUBLISHED_FACT_EVENT_TYPES), event.create_time < cutoff,
        *_tenant_scope(event.tenant_id, tenant_id),
    )
    if after:
        window = window.where(sa.tuple_(*position) > after)
    # 先按局部索引切一页键，再核实引用、尝试加锁。受保护和锁忙的行也占扫描额度。
    page = window.order_by(*position).limit(RETENTION_BATCH_SIZE).cte("retention_page")
    upper = sa.select(*page.c).order_by(*(c.desc() for c in page.c)).limit(1)
    available = window.add_columns(
        event.run_id, event.event_type, dispatch_start().label("is_start"),
    ).where(
        sa.tuple_(*position) <= upper.scalar_subquery(),
        ~_active_run_reference().exists(), ~_inflight_job_reference().exists(),
    )
    locked = available.order_by(*position).limit(RETENTION_BATCH_SIZE).with_for_update(skip_locked=True).cte()
    return sa.select(
        page.c.id, page.c.tenant_id, page.c.create_time,
        locked.c.run_id, locked.c.event_type, locked.c.is_start,
    ).select_from(page.outerjoin(locked, locked.c.id == page.c.id)).order_by(*page.c)


async def cleanup_stream_replay(
    session: AsyncSession,
    *,
    policy: RetentionPolicy,
    batch_size: int = RETENTION_BATCH_SIZE,
    tenant_id: str | None = None,
    cursor: RetentionCursor | None = None,
) -> int:
    """回收保留期外的**流增量重放数据**（`stream_type IS NOT NULL` 的 canonical 行）。

    候选只含流事件：可见消息（`stream_type IS NULL`）、模型摘要与**权威发布事实**
    （`PUBLISHED_FACT_EVENT_TYPES`，如 `ARTIFACT_CREATED`——历史读取渲染附件的唯一来源）
    走各自策略，这里永不触碰。
    活跃 Run 的重放数据必须保留到有安全快照/终态可接管；未结束 job 的输入边界内事件同样保留。
    行锁 + `SKIP LOCKED` 让并发清理者各自前进；软删让 seq 水位与唯一约束都不回退。
    """
    _require_batch_size(batch_size)
    now = await database_now(session)
    cutoff = now - timedelta(hours=policy.stream_replay_retention_hours)
    query = _stream_page(tenant_id, cutoff, cursor.events if cursor else None)
    rows = (await session.execute(query)).all()
    if cursor:
        last = rows[-1] if len(rows) == RETENTION_BATCH_SIZE else None
        cursor.events = (last.tenant_id, last.create_time, last.id) if last else None
    ids = [row.id for row in rows if row.event_type is not None and row.event_type not in TOOL_EVENTS]
    if len(ids) < batch_size:
        ids.extend(await _expired_tool_events(session, [
            row for row in rows if row.event_type in TOOL_EVENTS and row.run_id is not None
        ]))
    return await _soft_delete_events(session, ids=ids[:batch_size], now=now)


async def _expired_tool_events(
    session: AsyncSession,
    rows: Sequence[sa.Row[_StreamEvent]],
) -> list[uuid.UUID]:
    """每页只核对一次。页外或锁忙的开始事实保留，页内先删开始再删闭合证据。"""
    if not rows:
        return []
    owners = {(row.tenant_id, row.run_id) for row in rows}
    writes, retained = await read_writes(
        session, sa.tuple_(CanonicalEvent.tenant_id, CanonicalEvent.run_id).in_(owners),
        removing={row.id for row in rows},
    )
    protected = {owner for owner, data in writes.items() if data.pending or data.earlier}
    starts, closed = [], []
    for row in rows:
        owner = row.tenant_id, row.run_id
        if owner in protected:
            continue
        if row.is_start:
            starts.append(row.id)
        elif owner not in retained:
            closed.append(row.id)
    return starts + closed


async def cleanup_visible_history(
    session: AsyncSession,
    *,
    policy: RetentionPolicy,
    batch_size: int = RETENTION_BATCH_SIZE,
    tenant_id: str | None = None,
) -> int:
    """回收保留期外的**可见聊天历史**：只回收被最新摘要覆盖、且无活跃引用的旧消息。

    `history_retention_days = 0` 是显式语义"不按时间自动删除可见聊天历史"，直接返回 0。
    非 0 时也**不删**唯一摘要（`CONTEXT_SUMMARY` 不是候选类）、摘要之后的重建必需事件
    （`seq > covers_up_to_seq`）、活跃 Run 的消息与未结束 job 输入边界内的消息。
    """
    _require_batch_size(batch_size)
    if policy.history_retention_days == 0:
        return 0
    now = await database_now(session)
    cutoff = now - timedelta(days=policy.history_retention_days)
    candidates = (
        await session.scalars(
            sa.select(CanonicalEvent.id)
            .where(
                ((CanonicalEvent.is_deleted) == sa.false()),
                CanonicalEvent.event_type.in_(VISIBLE_MESSAGE_EVENT_TYPES),
                CanonicalEvent.stream_type.is_(None),
                CanonicalEvent.create_time < cutoff,
                *_tenant_scope(CanonicalEvent.tenant_id, tenant_id),
                _covered_by_latest_summary(),
                ~_active_run_reference().exists(),
                ~_inflight_job_reference().exists(),
            )
            .order_by(CanonicalEvent.create_time, CanonicalEvent.id)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
    ).all()
    return await _soft_delete_events(session, ids=candidates, now=now)


async def cleanup_notifications(
    session: AsyncSession,
    *,
    policy: RetentionPolicy,
    batch_size: int = RETENTION_BATCH_SIZE,
    tenant_id: str | None = None,
) -> int:
    """隐藏保留期外的通知行：只动**终态回执**（`DELIVERED`/`NOT_REQUIRED`）。

    `PENDING`/`DELIVERING`（仍可能重投）与 `UNKNOWN`（待核实）无论多老都保留——隐藏它们会丢掉
    唯一回执。feed 行不参与清理：`last_seq` 不因隐藏通知而重置（软删保留 seq 唯一性）。
    """
    _require_batch_size(batch_size)
    now = await database_now(session)
    cutoff = now - timedelta(days=policy.notification_retention_days)
    candidates = (
        await session.scalars(
            sa.select(ChannelNotification.id)
            .where(
                ((ChannelNotification.is_deleted) == sa.false()),
                ChannelNotification.create_time < cutoff,
                ChannelNotification.delivery_state.in_(FINAL_DELIVERY_STATES),
                *_tenant_scope(ChannelNotification.tenant_id, tenant_id),
            )
            .order_by(ChannelNotification.create_time, ChannelNotification.id)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
    ).all()
    if not candidates:
        return 0
    changed = await session.execute(
        sa.update(ChannelNotification)
        .where(ChannelNotification.id.in_(list(candidates)))
        .values(is_deleted=True, update_time=now)
        .returning(ChannelNotification.tenant_id, ChannelNotification.user_id)
    )
    for owner, user_id in set(changed):
        invalidate_after_commit(session, owner, user_id)
    await session.flush()
    return len(candidates)


def _pending_failure(exc: Exception) -> None:
    logger.warning("staged_upload_pending_check_failed", extra={"error_type": type(exc).__name__})


@dataclass(frozen=True, slots=True)
class _PendingUpload:
    item: UploadPublication
    marker: Path | None
    info: os.stat_result


def _pending_batch(
    store: NfsArtifactStore, tenant_id: str, cutoff: float, batch_size: int, cursor: RetentionCursor | None,
) -> dict[str, _PendingUpload]:
    """只读预检，限定租户、目录和批量。正常登记和发送均不做扫描。"""
    root = pending_root(store, tenant_id)
    batch: dict[str, _PendingUpload] = {}
    scan = cursor or RetentionCursor()
    try:
        if root.resolve() != root:
            raise ValueError("unsafe pending root")
        for name in scan.names(root):
            try:
                key = f"{STAGING_KEY_PREFIX}/{name}"
                item = UploadPublication(store, tenant_id, key)
                marker = item.pending_marker()
                info = (marker or item.directory).lstat()
                if info.st_mtime <= cutoff:
                    batch[key] = _PendingUpload(item, marker, info)
                    if len(batch) == batch_size:
                        break
            except (OSError, ValueError) as exc:
                _pending_failure(exc)
    except FileNotFoundError:
        scan.close()
        return batch
    except (OSError, ValueError) as exc:
        _pending_failure(exc)
    finally:
        if cursor is None:
            scan.close()
    return batch


async def _locked_keys(session: AsyncSession, tenant_id: str, keys: Sequence[str]) -> list[str]:
    """整批尝试取登记同一事务锁。获取失败只跳过，后续查询必须另起语句取得新快照。"""
    identities = {output_artifact_lock_identity(tenant_id, key): key for key in keys}
    identity = sa.func.unnest(sa.literal(list(identities), type_=sa.ARRAY(sa.Text))).column_valued("identity")
    locked = await session.scalars(
        sa.select(identity).where(sa.func.pg_try_advisory_xact_lock(sa.func.hashtextextended(identity, 0)))
    )
    return [identities[value] for value in locked]


def _unlink_unregistered(item: UploadPublication, marker: Path, info: os.stat_result) -> None:
    """只有通过内容核属的完整发布可以删除目标。中断写入只能回收私有目录内的单链接。"""
    try:
        item.published_stat()
    except FileNotFoundError:
        if info.st_nlink != 1:
            raise ValueError("unidentified staging references") from None
        if marker.name != WRITING:
            item.verified_checksum(marker)
    else:
        if info.st_nlink != 2:
            raise ValueError("unidentified staging references")
        item.verified_checksum(marker)
        if not os.path.samestat(info, item.linked_stat(marker)):
            raise ValueError("webchat publication changed")
        item.target.unlink()


def _reconcile_file(
    item: UploadPublication, marker: Path, info: os.stat_result, row: ChannelUpload | None,
) -> StagingCleanupAction:
    if row is not None:
        checksum = item.verified_checksum(marker)
        if (
            row.is_deleted or row.size != info.st_size or row.checksum != checksum
            or item.marker(row.user_id, row.entry_id, row.checksum) != marker
            or not os.path.samestat(info, item.linked_stat(marker))
        ):
            raise ValueError("webchat registration mismatch")
        action = StagingCleanupAction("CONFIRMED", row.id, item.storage_key)
    else:
        _unlink_unregistered(item, marker, info)
        action = StagingCleanupAction(ACTION_STAGING_REMOVED, None, item.storage_key, "unregistered")
    if not os.path.samestat(info, marker.lstat()):
        raise ValueError("webchat marker replaced")
    marker.unlink()
    return action


def _reconcile_publication(
    candidate: _PendingUpload, row: ChannelUpload | None, cutoff: float,
) -> StagingCleanupAction | None:
    item, marker = candidate.item, candidate.marker
    try:
        if item.pending_marker() != marker:
            raise ValueError("webchat staging changed")
        if marker is None:
            current = item.directory.lstat()
            if current.st_mtime > cutoff or not os.path.samestat(candidate.info, current):
                return None
            action = StagingCleanupAction(ACTION_STAGING_REMOVED, None, item.storage_key, "empty")
        else:
            with lock_pending(marker, candidate.info) as guard:
                info = os.fstat(guard.fileno())
                if info.st_mtime > cutoff or not os.path.samestat(info, marker.lstat()):
                    return None
                action = _reconcile_file(item, marker, info, row)
        item.directory.rmdir()
        return action
    except BlockingIOError:
        return StagingCleanupAction(ACTION_STAGING_PENDING, None, item.storage_key, "writing")
    except (OSError, ValueError) as exc:
        _pending_failure(exc)
        return None


async def _reconcile_pending(
    session: AsyncSession, store: NfsArtifactStore, tenant_id: str, cutoff: float, batch_size: int,
    cursor: RetentionCursor | None,
) -> list[StagingCleanupAction]:
    batch = await run_staging_io(partial(_pending_batch, store, tenant_id, cutoff, batch_size, cursor))
    if not batch:
        return []
    keys = await _locked_keys(session, tenant_id, list(batch))
    if not keys:
        return []
    rows = await session.scalars(sa.select(ChannelUpload).where(
        ChannelUpload.tenant_id == tenant_id, ChannelUpload.storage_key.in_(keys),
    ))
    # 任何同键历史冲突都保留。已受理 Run 的 upload_id 归属有登记行时只会解除临时链接。
    registered: dict[str, ChannelUpload] = {}
    conflicts: set[str] = set()
    for row in rows:
        if row.storage_key in registered:
            conflicts.add(row.storage_key)
        registered[row.storage_key] = row
    active = set(await session.scalars(sa.select(Artifact.storage_key).join(
        RunRecord, RunRecord.id == Artifact.run_id,
    ).where(
        Artifact.tenant_id == tenant_id, Artifact.storage_key.in_(keys), Artifact.is_deleted == sa.false(),
        RunRecord.tenant_id == tenant_id, RunRecord.is_deleted == sa.false(),
        RunRecord.status.in_(ACTIVE_RUN_STATUSES),
    )))
    actions: list[StagingCleanupAction] = []
    for key in keys:
        if key in conflicts:
            logger.warning("staged_upload_pending_multiple_registrations")
            continue
        if key in active:
            actions.append(StagingCleanupAction(ACTION_STAGING_ACTIVE_REFERENCE, None, key))
            continue
        action = await run_staging_io(
            partial(_reconcile_publication, batch[key], registered.get(key), cutoff)
        )
        if action:
            actions.append(action)
    return actions


def _pending_cleanup_required(store: NfsArtifactStore, row: ChannelUpload) -> bool:
    """未核实、锁忙或超出本批的异常文件，不能被普通过期清理绕过。"""
    if not row.storage_key.startswith(f"{STAGING_KEY_PREFIX}/"):
        return False
    try:
        publication = UploadPublication(store, row.tenant_id, row.storage_key)
        publication.directory.lstat()
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        _pending_failure(exc)
    return True


async def _active_uploads(session: AsyncSession, rows: Sequence[ChannelUpload]) -> set[str]:
    """锁定登记后按最新快照批量核验活跃引用，避免每行重复扫描制品。"""
    if not rows:
        return set()
    upload_id = Artifact.metadata_json["upload_id"].astext
    referenced = await session.scalars(
        sa.select(upload_id).distinct().select_from(Artifact)
        .join(RunRecord, RunRecord.id == Artifact.run_id)
        .where(
            sa.tuple_(Artifact.tenant_id, upload_id).in_([(row.tenant_id, str(row.id)) for row in rows]),
            RunRecord.tenant_id == Artifact.tenant_id,
            Artifact.is_deleted == sa.false(), RunRecord.is_deleted == sa.false(),
            RunRecord.status.in_(ACTIVE_RUN_STATUSES),
        )
    )
    return set(referenced)


def _staged_file_modified(store: NfsArtifactStore, row: ChannelUpload) -> datetime | None:
    """暂存文件的 mtime；键越界（`ValueError`）或文件缺失返回 `None`（只清行、不碰盘）。"""
    try:
        path = store.resolve(row.storage_key)
    except ValueError:
        return None
    if not path.is_file():
        return None
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


def _classify_staging(
    row: ChannelUpload,
    *,
    active: bool,
    store: NfsArtifactStore,
    grace_cutoff: datetime,
) -> StagingCleanupAction:
    if _pending_cleanup_required(store, row):
        return StagingCleanupAction(ACTION_STAGING_PENDING, row.id, row.storage_key)
    if active:
        return StagingCleanupAction(
            action=ACTION_STAGING_ACTIVE_REFERENCE,
            upload_id=row.id,
            storage_key=row.storage_key,
            detail="active_run_reference",
        )
    modified = _staged_file_modified(store, row)
    if modified is not None and modified > grace_cutoff:
        return StagingCleanupAction(
            action=ACTION_STAGING_GRACE,
            upload_id=row.id,
            storage_key=row.storage_key,
            detail="within_grace_period",
        )
    return StagingCleanupAction(
        action=ACTION_STAGING_REMOVED,
        upload_id=row.id,
        storage_key=row.storage_key,
        detail="expired",
    )


async def cleanup_staging_uploads(
    session: AsyncSession,
    *,
    artifact_root: str | Path,
    batch_size: int = RETENTION_BATCH_SIZE,
    grace_seconds: float = STAGING_GRACE_SECONDS,
    tenant_id: str | None = None,
    cursor: RetentionCursor | None = None,
) -> StagingCleanupReport:
    """清理过期未归属的暂存登记：**活跃引用与孤儿宽限保护**下软删行 + 删暂存文件。

    - 仍被在飞 Run 的已受理制品引用（`metadata_json.upload_id`）⇒ 不删；
    - 暂存文件 mtime 在宽限期内（写入仍在进行）⇒ 不删；
    - 文件缺失或键越界 ⇒ 只清行（不留悬空行），盘上什么都不碰；
    - 已受理 Run 自己的制品在**另一个键**上（硬链接），不因暂存清理消失。
    """
    _require_batch_size(batch_size)
    _require_grace_seconds(grace_seconds)
    store = NfsArtifactStore(artifact_root)
    now = await database_now(session)
    grace_cutoff = now - timedelta(seconds=grace_seconds)
    # 无行的孤儿没有可回推的租户，必须由维护入口显式提供受信租户。
    actions = [] if tenant_id is None else await _reconcile_pending(
        session, store, tenant_id, grace_cutoff.timestamp(), batch_size, cursor,
    )
    position = (ChannelUpload.tenant_id, ChannelUpload.expires_at, ChannelUpload.id)
    query = sa.select(ChannelUpload).where(
        ChannelUpload.is_deleted == sa.false(), ChannelUpload.expires_at <= now,
        *_tenant_scope(ChannelUpload.tenant_id, tenant_id),
    )
    if cursor and cursor.uploads:
        query = query.where(sa.tuple_(*position) > cursor.uploads)
    rows = (await session.scalars(
        query.order_by(*position).limit(batch_size).with_for_update(skip_locked=True)
    )).all()
    if cursor:
        last = rows[-1] if len(rows) == batch_size else None
        cursor.uploads = (last.tenant_id, last.expires_at, last.id) if last else None
    active = await _active_uploads(session, rows)
    for row in rows:
        action = _classify_staging(row, active=str(row.id) in active, store=store, grace_cutoff=grace_cutoff)
        actions.append(action)
        if action.action != ACTION_STAGING_REMOVED:
            continue
        row.is_deleted = True
        row.update_time = now
        _remove_staged_file(store, row)
    await session.flush()
    return StagingCleanupReport(actions=tuple(actions))


def _remove_staged_file(store: NfsArtifactStore, row: ChannelUpload) -> None:
    """删暂存文件（行已软删）：缺失是幂等清理的正常情形；其余 IO 失败留可观测告警。"""
    try:
        store.resolve(row.storage_key).unlink(missing_ok=True)
    except ValueError:
        logger.warning("staged_upload_key_out_of_root", extra={"upload_id": str(row.id)})
    except OSError as exc:
        logger.warning(
            "staged_upload_unlink_failed",
            extra={"upload_id": str(row.id), "error_type": type(exc).__name__},
        )


async def run_retention_sweep(
    session: AsyncSession,
    *,
    policy: RetentionPolicy,
    artifact_root: str | Path,
    batch_size: int = RETENTION_BATCH_SIZE,
    grace_seconds: float = STAGING_GRACE_SECONDS,
    tenant_id: str | None = None,
    leader_check: Callable[[], Awaitable[bool]] | None = None,
    cursor: RetentionCursor | None = None,
) -> RetentionReport:
    """各阶段在确认租约后独立提交，文件扫描和校验期间不持有事件行锁。"""
    async def still_leader() -> bool:
        return True if leader_check is None else await leader_check()

    stream_replay_removed = history_removed = notifications_removed = 0
    staging = StagingCleanupReport(actions=())
    if await still_leader():
        async with session.begin():
            stream_replay_removed = await cleanup_stream_replay(
                session, policy=policy, batch_size=batch_size, tenant_id=tenant_id, cursor=cursor,
            )
    if await still_leader():
        async with session.begin():
            history_removed = await cleanup_visible_history(
                session, policy=policy, batch_size=batch_size, tenant_id=tenant_id,
            )
    if await still_leader():
        async with session.begin():
            notifications_removed = await cleanup_notifications(
                session, policy=policy, batch_size=batch_size, tenant_id=tenant_id,
            )
    if await still_leader():
        async with session.begin():
            staging = await cleanup_staging_uploads(
                session, artifact_root=artifact_root, batch_size=batch_size, grace_seconds=grace_seconds,
                tenant_id=tenant_id, cursor=cursor,
            )
    report = RetentionReport(stream_replay_removed, history_removed, notifications_removed, staging)
    # 四类回收量各自记在 **amount**（条数进 label 会裂出无界时间序列）；节拍结局记 ok。
    record_counter(WEBCHAT_RETENTION_REMOVED_METRIC, stream_replay_removed, {"kind": "stream_replay"})
    record_counter(WEBCHAT_RETENTION_REMOVED_METRIC, history_removed, {"kind": "history"})
    record_counter(WEBCHAT_RETENTION_REMOVED_METRIC, notifications_removed, {"kind": "notifications"})
    record_counter(WEBCHAT_RETENTION_REMOVED_METRIC, staging.removed, {"kind": "staging_upload"})
    record_outcome(WEBCHAT_RETENTION_METRIC, "ok")
    logger.info("webchat_retention_sweep", extra={"summary": report.summary()})
    return report
