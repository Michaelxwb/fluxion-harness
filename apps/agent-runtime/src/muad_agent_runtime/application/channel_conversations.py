"""入口会话的创建、核属与标题（design §3.3 数据设计 / §3.4 接口设计 / §3.6 综合复核补充契约）。

职责与边界：

- **入口身份**：`RunRequest.channel.entry_id` 是入口账号的逻辑 UUID（Console 解析结论，
  必填）。会话归属、入口指针与终态通知都用它，**不从 `bot_id` 的字符串形状推断**；
  `bot_id` 只保留平台侧原值供出站路由。
- **显式会话核属**：tenant/user/agent/入口全部必配。跨租户、越权、借其他入口的会话一律
  `COMMON_NOT_FOUND`，不泄露存在性。
- **入口指针**：无显式会话的入口按 (tenant,user,agent,入口,外线线程) 五元组在锁内切换当前
  指针；指针缺失时按同一五元组取最近会话（升级连续性），无候选才新建（与消息同事务）。
- **标题**：复用 `conversation.title`——首条真实用户文本归一化后截取 80 个字符，纯附件用
  本地化占位；空会话由读取层显示「新会话」；**不为标题调用模型**。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from muad_api import AppError
from muad_api.error_codes import ErrorCode
from muad_common import process_settings
from muad_contracts import (
    RunRequest,
    RunStatus,
    web_surface_channels_from_settings,
)
from muad_contracts.platform_settings import parse_platform_settings
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only
from sqlalchemy.sql.elements import ColumnElement

from ..infrastructure.db_clock import database_now
from ..infrastructure.models.runtime import (
    CanonicalEvent,
    ChannelConversation,
    Conversation,
    RunRecord,
)
from .conversation_policy import ConversationPolicy

#: 标题上限：首条真实用户文本归一化后截取前 80 个字符（design §3.3）。
TITLE_MAX_CHARS = 80
#: 空会话的显示占位（读取层投影；不落库、不为标题调用模型）。
NEW_CONVERSATION_TITLE = "新会话"
#: 纯附件首条消息的本地化占位（按租户平台设置的 `locale.default_locale` 取）。
ATTACHMENT_TITLE_PLACEHOLDER = {"zh-CN": "[附件]", "en-US": "[Attachment]"}
DEFAULT_TITLE_LOCALE = "zh-CN"
#: 「当前会话」排序依据的**用户发言**事件类型（协议标识，不是配置）。
USER_MESSAGE_EVENT = "USER_MESSAGE"
#: 会话状态取值（协议标识，与 Runtime 既有 `conversation.status` 同词表）。
CONVERSATION_ACTIVE = "ACTIVE"
CONVERSATION_ARCHIVED = "ARCHIVED"

_WHITESPACE_RUN = re.compile(r"\s+")
#: 指针并发登记时的唯一索引列（与 0025 的 partial unique 同形）。
_POINTER_KEY_COLUMNS = (
    "tenant_id",
    "user_id",
    "agent_id",
    "channel_account_id",
    "external_thread_id",
)


@dataclass(frozen=True, slots=True)
class ConversationScope:
    """入口会话的核属维度：租户/用户/Agent/入口账号（可归属时）/外线线程。

    `entry_agnostic=False`（默认）：入口是硬核属维度——读写必须命中请求入口，越权一律 404。
    `entry_agnostic=True`：同一 user + Agent 跨入口共享会话（设计 RULE-im-006 / S-06），
    详情/历史/取消/删除/产物按 user + Agent 核属，入口只作来源元数据，不再作为可见性断言。
    """

    tenant_id: str
    user_id: uuid.UUID
    agent_id: uuid.UUID
    entry_id: uuid.UUID
    external_thread_id: str
    entry_agnostic: bool = False
    #: 跨入口共享的通道 allowlist（`entry_agnostic=True` 时生效）：只允许来源入口属于这些
    #: 通道；同一入口仅在来源行缺失时兼容放行，来源行存在仍按真实通道判定。
    #: None 表示不按通道过滤。
    channel_types: tuple[str, ...] | None = None


def scope_of(request: RunRequest, tenant_id: str) -> ConversationScope:
    """受理请求 → 会话核属维度（入口键/外线线程在这里一次性解析）。"""
    return ConversationScope(
        tenant_id=tenant_id,
        user_id=request.platform_user_id,
        agent_id=request.agent_id,
        entry_id=request.channel.entry_id,
        external_thread_id=request.channel.external_thread_id,
    )


def process_web_surface_channels() -> tuple[str, ...]:
    """本进程 Web 对话面的通道集合：内建基线 ∪ 当前 Secret 里配置的外部平台通道。

    Runtime 各处「是不是网页面」的判断统一走这里，别直接比 `WEB_SURFACE_CHANNELS`：
    新增外部平台只改平台配置，续聊/归档等路径自动跟进。外部平台配置是进程级的，改 Secret
    后需重启（与 Gateway/Console 一致）。
    """
    return web_surface_channels_from_settings(process_settings())


def conversation_scope_of(request: RunRequest, tenant_id: str) -> ConversationScope:
    """显式会话的核属：Web 面允许同 user + Agent 跨 Web 入口续聊，企微等 IM 通道保持严格。

    Web 面共用同一套会话数据，发送入口只决定本次 Run 的来源与投递路由，不改变会话的创建来源。
    来源通道 allowlist 由查询层强制，跨面（如从 Web 继续企微会话）仍 404。Web 面集合含外部
    JWT 平台通道（按平台配置动态合成），因此从 MSSW 建、MSSP 续同样共享。
    """
    scope = scope_of(request, tenant_id)
    allowed = process_web_surface_channels()
    if request.channel.type not in allowed:
        return scope
    return replace(scope, entry_agnostic=True, channel_types=allowed)


def normalize_title_text(text: str) -> str:
    """标题文本归一化：空白折叠为单空格并去首尾（不改变其余字符）。"""
    return _WHITESPACE_RUN.sub(" ", text).strip()


def attachment_title_placeholder(locale: str) -> str:
    """纯附件标题的本地化占位；未知 locale 回落 schema 默认（不编造语言）。"""
    return ATTACHMENT_TITLE_PLACEHOLDER.get(
        locale, ATTACHMENT_TITLE_PLACEHOLDER[DEFAULT_TITLE_LOCALE]
    )


def derive_title(text: str, *, has_attachments: bool, locale: str) -> str | None:
    """首条消息 → 标题：真实文本归一化后截取 80 字符；纯附件用本地化占位；否则无标题。"""
    normalized = normalize_title_text(text)
    if normalized:
        return normalized[:TITLE_MAX_CHARS]
    if has_attachments:
        return attachment_title_placeholder(locale)
    return None


def display_title(title: str | None) -> str:
    """空会话的读取层显示占位（不落库、不改写行）。"""
    return title if title else NEW_CONVERSATION_TITLE


def title_locale_of(settings: Mapping[str, Any] | None) -> str:
    """标题占位 locale：与执行默认同一份平台设置快照；坏文档在此显式失败，不静默回退。"""
    return parse_platform_settings(settings).locale.default_locale


def conversation_recency_key() -> ColumnElement[datetime]:
    """「当前会话」排序键：**用户最近发言**时间；从未发言回落 `create_time`。

    **不用 `conversation.update_time`**：`EventWriter._next_seq` 对任何事件（含后台收尾写向
    旧会话的 `MEMORY_CONSOLIDATED`）都会 bump 它，按它取最新会把 `/new` 刚建出的新会话顶掉，
    下一条入站（不带会话指针）落回旧会话。用户发言以 `USER_MESSAGE` 事件为准；新会话在用户
    下次发言前以 `create_time` 保持当前。
    """
    last_user_message_at = (
        sa.select(sa.func.max(CanonicalEvent.create_time))
        .where(
            CanonicalEvent.tenant_id == Conversation.tenant_id,
            CanonicalEvent.conversation_id == Conversation.id,
            CanonicalEvent.event_type == USER_MESSAGE_EVENT,
            ((CanonicalEvent.is_deleted) == sa.false()),
        )
        .correlate(Conversation)
        .scalar_subquery()
    )
    return sa.func.coalesce(last_user_message_at, Conversation.create_time)


#: Console 拥有的入口账号只读投影（同一 PG）：这里只需要 `id/tenant/channel` 判断来源通道。
_BOT_ACCOUNT = sa.table(
    "bot_account",
    sa.column("id", sa.Uuid()),
    sa.column("tenant_id", sa.String(64)),
    sa.column("channel", sa.String(32)),
    schema="control",
)


def channel_types_condition(
    tenant_id: str, entry_id: uuid.UUID | None, channel_types: tuple[str, ...] | None
) -> ColumnElement[bool] | None:
    """来源通道 allowlist：只允许 allowlist 内的来源；同一入口在来源行缺失时兼容放行。

    同一入口且 `control.bot_account` 行存在时，必须按真实通道判定（企微会话不能因为
    `entry_id` 恰好等于自身来源就绕过 Web allowlist）；只有来源行缺失的测试/历史数据才按
    「同一入口」兼容放行。跨入口一律要求来源行存在且通道在 allowlist 内。
    """
    if not channel_types:
        return None
    account = (
        sa.select(_BOT_ACCOUNT.c.id)
        .where(
            _BOT_ACCOUNT.c.id == Conversation.channel_account_id,
            _BOT_ACCOUNT.c.tenant_id == tenant_id,
        )
        .correlate(Conversation)
    )
    if entry_id is None:
        # 会话本身的来源无需跨入口探测。沿用同入口的缺行语义，有来源行则必须属于 Web。
        blocked = sa.or_(_BOT_ACCOUNT.c.channel.is_(None), _BOT_ACCOUNT.c.channel.not_in(channel_types))
        return sa.and_(Conversation.channel_account_id.is_not(None), ~account.where(blocked).exists())
    web_source = Conversation.channel_account_id.in_(
        sa.select(_BOT_ACCOUNT.c.id).where(
            _BOT_ACCOUNT.c.tenant_id == tenant_id,
            _BOT_ACCOUNT.c.channel.in_(channel_types),
        )
    )
    return sa.or_(
        sa.and_(Conversation.channel_account_id == entry_id, ~account.exists()),
        web_source,
    )


def _scope_conditions(scope: ConversationScope) -> list[Any]:
    conditions: list[Any] = [
        Conversation.tenant_id == scope.tenant_id,
        Conversation.user_id == scope.user_id,
        Conversation.agent_id == scope.agent_id,
        ((Conversation.is_deleted) == sa.false()),
    ]
    channel_condition = channel_types_condition(
        scope.tenant_id, scope.entry_id, scope.channel_types
    )
    if channel_condition is not None:
        conditions.append(channel_condition)
    return conditions


#: 占用「活跃会话」名额的 Run 状态（与 `uq_run_record_active_conversation` 同源）。
_ACTIVE_RUN_STATUSES = (
    RunStatus.CREATED,
    RunStatus.RUNNING,
    RunStatus.WAITING_TOOL,
    RunStatus.WAITING_INPUT,
)
#: 单次请求最多归档的旧会话数：配置下调后的一次性收敛也有界。
MAX_ARCHIVE_PER_REQUEST = 100


def _entry_condition(scope: ConversationScope) -> Any:
    """入口谓词与核属同口径：只命中请求的入口账号。"""
    return Conversation.channel_account_id == scope.entry_id


def _live_active_conditions(scope: ConversationScope, cutoff: datetime | None) -> list[Any]:
    """计入上限的会话：本入口、未删除、ACTIVE、未超过保留期。"""
    conditions = [
        *_scope_conditions(scope),
        _entry_condition(scope),
        Conversation.status == CONVERSATION_ACTIVE,
    ]
    if cutoff is not None:
        conditions.append(
            sa.func.coalesce(Conversation.last_message_at, Conversation.create_time) >= cutoff
        )
    return conditions


def _no_active_run() -> Any:
    return ~sa.exists().where(
        RunRecord.conversation_id == Conversation.id,
        RunRecord.status.in_(_ACTIVE_RUN_STATUSES),
        ((RunRecord.is_deleted) == sa.false()),
    )


async def lock_conversation_scope(session: AsyncSession, scope: ConversationScope) -> None:
    """同一 (tenant,user,agent,入口) 的建会话/归档串行化（事务级 advisory lock）。"""
    key = f"conversation-limit:{scope.tenant_id}:{scope.user_id}:{scope.agent_id}:{scope.entry_id}"
    await session.execute(
        sa.select(sa.func.pg_advisory_xact_lock(sa.cast(sa.func.hashtext(key), sa.BigInteger)))
    )


async def count_active_conversations(
    session: AsyncSession,
    scope: ConversationScope,
    *,
    cutoff: datetime | None,
    exclude_conversation_id: uuid.UUID | None = None,
) -> int:
    """当前入口的活跃会话数（保留期外的历史不计入上限）。"""
    conditions = _live_active_conditions(scope, cutoff)
    if exclude_conversation_id is not None:
        conditions.append(Conversation.id != exclude_conversation_id)
    return int(
        await session.scalar(
            sa.select(sa.func.count()).select_from(Conversation).where(*conditions)
        )
        or 0
    )


async def archive_oldest_idle_conversations(
    session: AsyncSession,
    scope: ConversationScope,
    *,
    cutoff: datetime | None,
    now: datetime,
    limit: int,
    exclude_conversation_id: uuid.UUID | None = None,
) -> int:
    """归档最旧的空闲活跃会话；有活跃 Run 的会话不选（不打断正在执行/等待的对话）。"""
    if limit <= 0:
        return 0
    conditions = [*_live_active_conditions(scope, cutoff), _no_active_run()]
    if exclude_conversation_id is not None:
        conditions.append(Conversation.id != exclude_conversation_id)
    ids = (
        await session.scalars(
            sa.select(Conversation.id)
            .where(*conditions)
            .order_by(
                sa.func.coalesce(Conversation.last_message_at, Conversation.create_time).asc(),
                Conversation.id.asc(),
            )
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    if not ids:
        return 0
    await session.execute(
        sa.update(Conversation)
        .where(Conversation.id.in_(ids))
        .values(status=CONVERSATION_ARCHIVED, update_time=now)
    )
    await session.flush()
    return len(ids)


async def promote_archived_conversation(
    session: AsyncSession,
    conversation: Conversation,
    scope: ConversationScope,
    policy: ConversationPolicy,
    *,
    now: datetime,
) -> int:
    """继续历史会话：恢复 ACTIVE，并尽力归档最旧空闲会话；返回仍超出的名额。

    「继续未失效历史」优先于数量上限：若其余活跃会话都有正在执行的 Run，允许暂时超出，
    由下一次新建会话收敛；不能把用户正在等的确认/执行归档掉来凑数。
    """
    # 与新建会话共用同一把 scope 锁：恢复 + 归档的计数/选择不会互相穿插。
    await lock_conversation_scope(session, scope)
    conversation.status = CONVERSATION_ACTIVE
    conversation.update_time = now
    await session.flush()
    cutoff = policy.retention_cutoff(now)
    active = await count_active_conversations(session, scope, cutoff=cutoff)
    needed = active - policy.max_conversations_per_entry
    if needed <= 0:
        return 0
    archived = await archive_oldest_idle_conversations(
        session,
        scope,
        cutoff=cutoff,
        now=now,
        limit=min(needed, MAX_ARCHIVE_PER_REQUEST),
        exclude_conversation_id=conversation.id,
    )
    return max(0, needed - archived)


async def enforce_conversation_limit(
    session: AsyncSession,
    scope: ConversationScope,
    policy: ConversationPolicy,
    *,
    now: datetime,
    extra_slots: int,
) -> int:
    """为新会话腾出 `extra_slots` 个活跃名额；返回仍缺的名额（0 即满足）。

    归档是**软状态**：ARCHIVED 会话仍保留全部历史，保留期内可继续。全部活跃会话都有
    正在执行的 Run 时返回缺口，由调用方显式拒绝（不静默清掉正在用的对话）。
    """
    cutoff = policy.retention_cutoff(now)
    active = await count_active_conversations(session, scope, cutoff=cutoff)
    needed = active + extra_slots - policy.max_conversations_per_entry
    if needed <= 0:
        return 0
    archived = await archive_oldest_idle_conversations(
        session,
        scope,
        cutoff=cutoff,
        now=now,
        limit=min(needed, MAX_ARCHIVE_PER_REQUEST),
    )
    return max(0, needed - archived)


def assert_entry_attribution(conversation: Conversation, scope: ConversationScope) -> None:
    """入口核属（严格）：会话必须属于请求的入口账号；跨入口一律 `COMMON_NOT_FOUND`。

    `scope.entry_agnostic=True` 时跳过：同一 user + Agent 跨入口共享会话，入口不是边界。
    """
    if scope.entry_agnostic:
        return
    if conversation.channel_account_id != scope.entry_id:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)


async def load_explicit_conversation_with_active_run(
    session: AsyncSession,
    scope: ConversationScope,
    conversation_id: uuid.UUID,
    *,
    active_statuses: Sequence[RunStatus],
) -> tuple[Conversation, RunRecord | None]:
    """显式会话核属 + 该会话活跃 Run：一条 SQL 取齐，语义与两次独立读一致。

    活跃 Run 用标量子查询取一行；`uq_run_record_active_conversation` 保证至多一个。
    入口核属仍走 `assert_entry_attribution`，缺失/越权仍抛 `COMMON_NOT_FOUND`。
    """
    statement = _conversation_with_active_run(scope, active_statuses)
    row = (await session.execute(statement.where(Conversation.id == conversation_id))).first()
    if row is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    conversation, active_run = row
    assert_entry_attribution(conversation, scope)
    return conversation, active_run


def _conversation_with_active_run(
    scope: ConversationScope, active_statuses: Sequence[RunStatus]
) -> sa.Select[tuple[Conversation, RunRecord | None]]:
    active = aliased(RunRecord)
    active_id = (
        sa.select(active.id)
        .where(
            active.tenant_id == Conversation.tenant_id,
            active.conversation_id == Conversation.id,
            active.status.in_(active_statuses),
            ((active.is_deleted) == sa.false()),
        )
        .limit(1)
        .scalar_subquery()
    )
    return (
        sa.select(Conversation, sa.Nullable(RunRecord))
        .outerjoin(RunRecord, RunRecord.id == active_id)
        .where(*_scope_conditions(scope))
    )


async def load_explicit_conversation(
    session: AsyncSession, scope: ConversationScope, conversation_id: uuid.UUID
) -> Conversation:
    """显式会话核属：租户/用户/Agent/入口同时成立，否则 `COMMON_NOT_FOUND`（不泄露存在性）。"""
    conversation = await session.scalar(
        sa.select(Conversation).where(
            Conversation.id == conversation_id, *_scope_conditions(scope)
        )
    )
    if conversation is None:
        raise AppError(ErrorCode.COMMON_NOT_FOUND)
    assert_entry_attribution(conversation, scope)
    return conversation


def _pointer_conditions(scope: ConversationScope) -> list[Any]:
    return [
        ChannelConversation.tenant_id == scope.tenant_id,
        ChannelConversation.user_id == scope.user_id,
        ChannelConversation.agent_id == scope.agent_id,
        ChannelConversation.channel_account_id == scope.entry_id,
        ChannelConversation.external_thread_id == scope.external_thread_id,
        ((ChannelConversation.is_deleted) == sa.false()),
    ]


async def lock_pointer(
    session: AsyncSession, scope: ConversationScope
) -> ChannelConversation | None:
    """按五元组取当前指针行锁（`SELECT ... FOR UPDATE`）。"""
    pointer: ChannelConversation | None = await session.scalar(
        sa.select(ChannelConversation).where(*_pointer_conditions(scope)).with_for_update()
    )
    return pointer


async def register_pointer(
    session: AsyncSession, scope: ConversationScope, conversation_id: uuid.UUID
) -> None:
    """登记/切换当前指针：已有行**原地更新**；缺失时插入（并发落败者回读并锁，不建第二行）。"""
    existing = await lock_pointer(session, scope)
    if existing is not None:
        existing.conversation_id = conversation_id
        existing.update_time = sa.func.now()
        await session.flush()
        return
    inserted = await session.scalar(
        pg_insert(ChannelConversation)
        .values(
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
            agent_id=scope.agent_id,
            channel_account_id=scope.entry_id,
            external_thread_id=scope.external_thread_id,
            conversation_id=conversation_id,
        )
        .on_conflict_do_nothing(
            index_elements=list(_POINTER_KEY_COLUMNS),
            index_where=sa.text("is_deleted = false"),
        )
        .returning(ChannelConversation.id)
    )
    if inserted is None:
        existing = await lock_pointer(session, scope)
        if existing is None:
            raise AppError(ErrorCode.COMMON_INTERNAL_ERROR)
        existing.conversation_id = conversation_id
        existing.update_time = sa.func.now()
    await session.flush()


async def create_entry_conversation(
    session: AsyncSession, scope: ConversationScope, *, last_message_at: datetime
) -> Conversation:
    """新建入口会话：归因 (tenant,user,agent,入口,线程)，空标题、`last_seq=0`、无活跃 Run。

    不触碰任何既有会话/ Run（设计 API-08：新建不取消旧会话）。
    """
    conversation = Conversation(
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
        agent_id=scope.agent_id,
        status=CONVERSATION_ACTIVE,
        last_seq=0,
        channel_account_id=scope.entry_id,
        external_thread_id=scope.external_thread_id or None,
        last_message_at=last_message_at,
    )
    session.add(conversation)
    await session.flush()
    return conversation


def record_user_message(
    conversation: Conversation, *, text: str, has_attachments: bool, locale: str, at: datetime
) -> None:
    """真实可见用户消息事务内更新会话：`last_message_at` + **首条**标题（标题不调模型）。"""
    conversation.last_message_at = at
    if conversation.title is None:
        conversation.title = derive_title(text, has_attachments=has_attachments, locale=locale)


def _entry_thread_condition(scope: ConversationScope) -> ColumnElement[bool]:
    return sa.and_(
        _entry_condition(scope),
        sa.func.coalesce(Conversation.external_thread_id, "") == scope.external_thread_id,
    )


def _current_pointer_condition(scope: ConversationScope) -> ColumnElement[bool]:
    pointer_id = (
        sa.select(ChannelConversation.conversation_id)
        .where(*_pointer_conditions(scope))
        .scalar_subquery()
    )
    return sa.and_(Conversation.id == pointer_id, _entry_thread_condition(scope))


def _latest_entry_thread[Row: tuple[object, ...]](
    statement: sa.Select[Row], scope: ConversationScope
) -> sa.Select[Row]:
    return (
        statement.where(_entry_thread_condition(scope))
        .order_by(conversation_recency_key().desc(), Conversation.create_time.desc())
        .limit(1)
    )


async def resolve_source_conversation(
    session: AsyncSession,
    scope: ConversationScope,
    *,
    conversation_id: uuid.UUID | None,
) -> Conversation | None:
    """精确控制（停止/取消）的来源会话定位：**只读** —— 不创建会话、不移动指针。

    - 显式会话（网页）：`load_explicit_conversation` 的核属（tenant/user/agent/入口），未命中
      即 `COMMON_NOT_FOUND`（不泄露存在性）；
    - 入口+外线线程（入口指针）：当前指针目标 → 同线程最近会话 → `None`（该来源还没有会话
      ⇒ 它没有活跃 Run，`NO_ACTIVE_RUN` 由调用方裁决）。

    与 `resolve_pointer_conversation` 的关键区别：定位不到**不建新会话** —— 一条停止命令不该
    凭空造出一个会话；不可归属入口（无入口身份）同样返回 `None`，不退回 (tenant,user,agent)
    的最新会话（那正是 RISK-F03 要避免的「取消最新 Run」）。
    """
    if conversation_id is not None:
        return await load_explicit_conversation(session, scope, conversation_id)
    statement = sa.select(Conversation).where(*_scope_conditions(scope))
    target = await session.scalar(statement.where(_current_pointer_condition(scope)))
    if target is not None:
        return target
    return (await session.scalars(_latest_entry_thread(statement, scope))).first()


async def precheck_pointer_active_run(
    session: AsyncSession, scope: ConversationScope
) -> RunRecord | None:
    """预检只观察当前会话及活跃 Run，指针缺失时也不创建即将回滚的行。"""
    statement = _conversation_with_active_run(scope, _ACTIVE_RUN_STATUSES).options(
        load_only(Conversation.id),
        load_only(RunRecord.id, RunRecord.tenant_id, RunRecord.conversation_id, RunRecord.status),
    )
    pointed = statement.where(_current_pointer_condition(scope))
    row = (await session.execute(pointed)).first()
    if row is None:
        row = (await session.execute(_latest_entry_thread(statement, scope))).first()
    return None if row is None else row[1]


async def resolve_pointer_conversation(
    session: AsyncSession, scope: ConversationScope
) -> tuple[Conversation, RunRecord | None]:
    """锁定当前指针后用新语句复核会话及活跃 Run，避免读到等待行锁前的快照。"""
    # 与 /new 同序，避免恢复归档会话时持指针行锁反向等待 scope 锁。
    await lock_conversation_scope(session, scope)
    pointer = await lock_pointer(session, scope)
    statement = _conversation_with_active_run(scope, _ACTIVE_RUN_STATUSES)
    if pointer is not None:
        pointed = statement.where(
            Conversation.id == pointer.conversation_id, _entry_thread_condition(scope)
        )
        row = (await session.execute(pointed)).first()
        if row is not None:
            return row[0], row[1]
    row = (await session.execute(_latest_entry_thread(statement, scope))).first()
    if row is None:
        candidate = await create_entry_conversation(
            session, scope, last_message_at=await database_now(session)
        )
        active = None
    else:
        candidate, active = row
    await register_pointer(session, scope, candidate.id)
    return candidate, active
