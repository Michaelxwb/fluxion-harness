"""TASK-002 / FX-05：conversation 的 `client_ref`（上游本地会话 id）关联键。

覆盖：

- 模型声明：`client_ref` 可空、`(tenant_id, client_ref) WHERE is_deleted = false` 部分唯一索引；
- 迁移 0075：up → down → up 可逆且可重复（迁移链其余 revision 是 PG 专属，本机无 PG，
  因此用假 `op` 记录 Alembic 调用，验证 DDL 语句而不是整链执行）；
- 创建链路持久化：`create_entry_conversation(..., client_ref=...)` 落库后可按 client_ref 查回；
- 按 client_ref 软删：走既有 `ConversationDeletionService`（`is_deleted` 语义），删除后不再可查，
  重复删除幂等；
- 唯一性：同租户两个未删会话使用相同 client_ref 在数据库层冲突；
- 请求契约与网关透传：内部 `CreateConversationRequest` / 公开 `WebchatConversationCreate`
  接受可选 client_ref，`RuntimeClient` 把它带进 `/v1/conversations` 请求体。

数据库用 SQLite 内存库（不依赖外部 `DATABASE_URL`），只建本用例需要的表。SQLite 不支持
`postgresql_where`，索引在 SQLite 上退化为全表唯一：本用例只断言「两个未删会话冲突」这一在
PG/SQLite 下都成立的事实；「软删后可复用同一 client_ref」由 PG 的部分谓词保证，这里用模型/
迁移定义（含 `is_deleted = false` 谓词）静态断言覆盖。
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import muad_agent_runtime.application.conversation_deletion as conversation_deletion
from muad_agent_runtime.application.channel_conversations import (
    ConversationScope,
    create_entry_conversation,
)
from muad_agent_runtime.application.dto import CreateConversationRequest
from muad_agent_runtime.application.webchat_history import WebchatHistoryService
from muad_agent_runtime.infrastructure.models.runtime import Conversation
from muad_contracts import ChannelContext
from muad_contracts.webchat import WebchatConversationCreate
from muad_im_gateway.application.runtime_client import RuntimeClient

pytestmark = pytest.mark.unit

TENANT = "tenant-client-ref"
USER = uuid.UUID("11111111-1111-4111-8111-111111111111")
AGENT = uuid.UUID("22222222-2222-4222-8222-222222222222")
ENTRY = uuid.UUID("33333333-3333-4333-8333-333333333333")
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class _SyncAsAsyncSession:
    """把同步 Session 包成服务层需要的 await 面（只用于无 PG 的单测）。

    服务层只用到 `add/flush/commit/execute/scalar/get/rollback`，语义与 `AsyncSession` 一致。
    """

    def __init__(self, session: Session) -> None:
        self.sync = session

    def add(self, instance: object) -> None:
        self.sync.add(instance)

    async def flush(self) -> None:
        self.sync.flush()

    async def commit(self) -> None:
        self.sync.commit()

    async def rollback(self) -> None:
        self.sync.rollback()

    async def execute(self, statement: object) -> object:
        return self.sync.execute(statement)

    async def scalar(self, statement: object) -> object:
        return self.sync.scalar(statement)

    async def get(self, entity: object, ident: object) -> object:
        return self.sync.get(entity, ident)


class _NoRuns:
    """删除编排的 Run 取消端口替身：本用例没有活跃 Run，被调用即说明行为越界。"""

    async def cancel_run(self, run_id: uuid.UUID, tenant_id: str) -> None:
        raise AssertionError(f"unexpected cancel_run({run_id}, {tenant_id})")


def _create_support_tables(engine: sa.Engine) -> None:
    """删除服务会 UPDATE 指针/通知（Run 查询读 run_record）；按真实列名建最小表。"""
    metadata = sa.MetaData()
    sa.Table(
        "channel_conversation",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.String(64)),
        sa.Column("conversation_id", sa.Uuid()),
        sa.Column("is_deleted", sa.Boolean()),
        sa.Column("update_time", sa.DateTime(timezone=True)),
        schema="runtime",
    )
    sa.Table(
        "channel_notification",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.String(64)),
        sa.Column("user_id", sa.Uuid()),
        sa.Column("conversation_id", sa.Uuid()),
        sa.Column("is_deleted", sa.Boolean()),
        sa.Column("update_time", sa.DateTime(timezone=True)),
        schema="runtime",
    )
    sa.Table(
        "run_record",
        metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.String(64)),
        sa.Column("conversation_id", sa.Uuid()),
        sa.Column("status", sa.String(16)),
        sa.Column("is_deleted", sa.Boolean()),
        schema="runtime",
    )
    for table in metadata.sorted_tables:
        table.create(engine)


@pytest.fixture()
def engine() -> sa.Engine:
    # schema="runtime" → SQLite 没有 schema 概念，用翻译映射落到 main。
    engine = sa.create_engine(
        "sqlite://",
        execution_options={"schema_translate_map": {None: None, "runtime": None}},
    )

    @sa.event.listens_for(engine, "connect")
    def _register_pg_compat_functions(dbapi_connection: object, _record: object) -> None:
        # 模型/创建原语依赖 PG server_default；SQLite 内存库补同名函数即可，不改变被测语义。
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        try:
            cursor.execute("SELECT 1")
        finally:
            cursor.close()
        dbapi_connection.create_function("now", 0, lambda: NOW.strftime("%Y-%m-%d %H:%M:%S"))  # type: ignore[attr-defined]
        # `sa.Uuid` 在 SQLite 上以 32 位无连字符 hex 存；server default 不走 bind processor，
        # 这里返回同形字符串，保证后续按 UUID 绑定查询能命中。
        dbapi_connection.create_function(  # type: ignore[attr-defined]
            "gen_random_uuid", 0, lambda: uuid.uuid4().hex
        )
    Conversation.__table__.create(engine)
    _create_support_tables(engine)
    yield engine
    engine.dispose()


@pytest.fixture()
def session(engine: sa.Engine) -> _SyncAsAsyncSession:
    sync_session = Session(engine)
    yield _SyncAsAsyncSession(sync_session)
    sync_session.close()


def _scope() -> ConversationScope:
    return ConversationScope(
        tenant_id=TENANT,
        user_id=USER,
        agent_id=AGENT,
        entry_id=ENTRY,
        external_thread_id="",
    )


def _conversation(client_ref: str, *, tenant_id: str = TENANT) -> Conversation:
    # 显式给时间戳：SQLite 会求值 PG 的 server_default now()（本机没有该函数）。
    return Conversation(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        client_ref=client_ref,
        create_time=NOW,
        update_time=NOW,
        is_deleted=False,
    )


# --- 1. 模型 / 索引声明 ---------------------------------------------------------------


def test_conversation_declares_client_ref_with_partial_unique_index() -> None:
    column = Conversation.__table__.c.client_ref
    assert column.nullable is True
    assert isinstance(column.type, sa.String)
    assert column.type.length == 256

    index = next(
        i for i in Conversation.__table__.indexes if i.name == "uq_conversation_tenant_client_ref"
    )
    assert index.unique is True
    assert [c.name for c in index.columns] == ["tenant_id", "client_ref"]
    predicate = index.dialect_options["postgresql"]["where"]
    assert "is_deleted = false" in str(predicate).lower()


# --- 2. 迁移 0075 up → down → up ------------------------------------------------------


def _load_migration():
    path = (
        Path(__file__).resolve().parents[2]
        / "migrations"
        / "versions"
        / "0075_conversation_client_ref.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0075", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _RecordingOp:
    """记录迁移 op 调用，避免依赖真实数据库。"""

    def __init__(self, calls: list[tuple[str, tuple, dict]]) -> None:
        self._calls = calls

    def add_column(self, *args, **kwargs) -> None:
        self._calls.append(("add_column", args, kwargs))

    def create_index(self, *args, **kwargs) -> None:
        self._calls.append(("create_index", args, kwargs))

    def drop_index(self, *args, **kwargs) -> None:
        self._calls.append(("drop_index", args, kwargs))

    def drop_column(self, *args, **kwargs) -> None:
        self._calls.append(("drop_column", args, kwargs))


def _run_migration(monkeypatch: pytest.MonkeyPatch) -> tuple[object, list[tuple[str, tuple, dict]]]:
    module = _load_migration()
    calls: list[tuple[str, tuple, dict]] = []
    monkeypatch.setattr(module, "op", _RecordingOp(calls))
    return module, calls


def test_migration_0075_revision_follows_main_0073() -> None:
    module = _load_migration()
    # 主分支已占用 0074，本迁移必须顺延并指向它，否则 Alembic 双头。
    assert module.revision == "0075"
    assert module.down_revision == "0074"


def test_migration_0075_up_down_up_is_reversible(monkeypatch: pytest.MonkeyPatch) -> None:
    module, calls = _run_migration(monkeypatch)
    module.upgrade()
    module.downgrade()
    module.upgrade()
    assert [call[0] for call in calls] == [
        "add_column",
        "create_index",
        "drop_index",
        "drop_column",
        "add_column",
        "create_index",
    ]
    # upgrade 两次的形状完全一致（可重复执行同一正向变更集）。
    assert _call_shape(calls[0]) == _call_shape(calls[4])
    assert _call_shape(calls[1]) == _call_shape(calls[5])


def test_migration_0075_schema_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    module, calls = _run_migration(monkeypatch)
    module.upgrade()

    table_name, column = calls[0][1][0], calls[0][1][1]
    assert table_name == "conversation"
    assert calls[0][2]["schema"] == "runtime"
    assert column.name == "client_ref"
    assert column.nullable is True
    assert isinstance(column.type, sa.String) and column.type.length == 256

    index_name, index_table, index_columns = calls[1][1][:3]
    assert index_name == "uq_conversation_tenant_client_ref"
    assert index_table == "conversation"
    assert tuple(index_columns) == ("tenant_id", "client_ref")
    assert calls[1][2]["unique"] is True
    assert calls[1][2]["schema"] == "runtime"
    assert "is_deleted = false" in str(calls[1][2]["postgresql_where"]).lower()


def _call_shape(call: tuple[str, tuple, dict]) -> tuple:
    name, args, kwargs = call
    if name == "add_column":
        column = args[1]
        return (name, args[0], column.name, str(column.type), column.nullable, kwargs["schema"])
    return (name, args[0], args[1], tuple(args[2]), kwargs["unique"], str(kwargs["postgresql_where"]))


# --- 3. 创建持久化 + 按 client_ref 查回 ------------------------------------------------


async def test_create_with_client_ref_is_queryable(session: _SyncAsAsyncSession) -> None:
    created = await create_entry_conversation(
        session, _scope(), last_message_at=NOW, client_ref="local-session-1"
    )
    assert created.client_ref == "local-session-1"

    service = WebchatHistoryService(session)  # type: ignore[arg-type]
    found = await service.find_conversation_by_client_ref(
        tenant_id=TENANT, user_id=USER, client_ref="local-session-1"
    )
    assert found is not None
    assert found.id == created.id

    scope_view = await service.get_conversation_scope_by_client_ref(
        tenant_id=TENANT, user_id=USER, client_ref="local-session-1"
    )
    assert scope_view.conversation_id == created.id
    assert scope_view.entry_id == ENTRY
    assert scope_view.agent_id == AGENT


# --- 4. 按 client_ref 软删 -------------------------------------------------------------


async def test_soft_delete_by_client_ref_hides_conversation(
    session: _SyncAsAsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fixed_now(_session: object) -> datetime:
        return NOW

    monkeypatch.setattr(conversation_deletion, "database_now", _fixed_now)

    created = await create_entry_conversation(
        session, _scope(), last_message_at=NOW, client_ref="orphan-session"
    )
    service = WebchatHistoryService(session)  # type: ignore[arg-type]

    receipt = await service.delete_conversation_by_client_ref(
        tenant_id=TENANT, user_id=USER, client_ref="orphan-session", runs=_NoRuns()
    )
    assert receipt["client_ref"] == "orphan-session"
    assert receipt["conversation_id"] == str(created.id)
    assert receipt["deleted"] is True

    # 既有 is_deleted 语义：删除后查询不到（仅含已删行时可见 tombstone）。
    assert (
        await service.find_conversation_by_client_ref(
            tenant_id=TENANT, user_id=USER, client_ref="orphan-session"
        )
        is None
    )
    session.sync.expire_all()
    row = session.sync.get(Conversation, created.id)
    assert row is not None and row.is_deleted is True

    # 重复删除幂等：同一回执，不再取消 Run。
    again = await service.delete_conversation_by_client_ref(
        tenant_id=TENANT, user_id=USER, client_ref="orphan-session", runs=_NoRuns()
    )
    assert again["conversation_id"] == str(created.id)
    assert again["deleted"] is True

    # 完全不存在时同样幂等成功（上游清理重试用）。
    missing = await service.delete_conversation_by_client_ref(
        tenant_id=TENANT, user_id=USER, client_ref="never-existed", runs=_NoRuns()
    )
    assert missing["conversation_id"] is None
    assert missing["deleted"] is True


# --- 5. 唯一性（同租户未删会话） --------------------------------------------------------


def test_duplicate_active_client_ref_conflicts(engine: sa.Engine) -> None:
    with Session(engine) as sync_session:
        sync_session.add(_conversation("dup-ref"))
        sync_session.add(_conversation("dup-ref"))
        with pytest.raises(IntegrityError):
            sync_session.commit()
        sync_session.rollback()

    # 不同租户可以使用相同 client_ref（索引第一列是 tenant_id）。
    with Session(engine) as sync_session:
        sync_session.add(_conversation("dup-ref", tenant_id="other-tenant"))
        sync_session.commit()


# --- 6. 请求契约 / 网关透传 -------------------------------------------------------------


def test_create_conversation_contracts_accept_optional_client_ref() -> None:
    channel = ChannelContext(type="WEBCHAT", entry_id=ENTRY, bot_id="bot-1")

    assert CreateConversationRequest(
        agent_id=AGENT, platform_user_id=USER, channel=channel
    ).client_ref is None
    assert (
        CreateConversationRequest(
            agent_id=AGENT,
            platform_user_id=USER,
            channel=channel,
            client_ref="local-session-1",
        ).client_ref
        == "local-session-1"
    )

    assert WebchatConversationCreate().client_ref is None
    assert (
        WebchatConversationCreate(client_ref="local-session-1").client_ref
        == "local-session-1"
    )


async def test_runtime_client_forwards_client_ref() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "code": "0",
                "msg": "成功",
                "data": {"conversation_id": str(uuid.uuid4()), "entry_id": str(ENTRY)},
            },
        )

    client = RuntimeClient("http://runtime.test", transport=httpx.MockTransport(handler))
    try:
        await client.create_conversation(
            AGENT,
            USER,
            tenant_id=TENANT,
            channel=ChannelContext(type="WEBCHAT", entry_id=ENTRY, bot_id="bot-1"),
            client_ref="local-session-1",
        )
    finally:
        await client.aclose()

    body = json.loads(captured[0].content.decode("utf-8"))
    assert body["client_ref"] == "local-session-1"
