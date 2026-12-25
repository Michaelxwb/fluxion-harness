"""Session-aware audit batch writes and process-level per-table micro-batching (TASK-011).

- 调用方已有事务：`write_audit_entries_in_session(session, entries)` 在同一 session 内用保存点
  批写并在批失败时回退单条隔离坏行；绝不 commit/嵌套新事务。
- 独立审计（无事件/完成事务）：`AuditBatcher` 按审计表在进程内合并**已就绪**请求，低并发直接
  flush、不等待串行调用方下一次提交；有界队列背压、caller await commit、坏行独立事务隔离、
  shutdown 处理完 pending 并拒绝新请求；不建 Redis 队列/补偿链/通用批处理框。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import sqlalchemy as sa
from muad_logging import get_logger
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.db import SessionFactoryProvider
from ..infrastructure.models.runtime import (
    EgressAudit,
    ModelInvocationAudit,
    ToolCallAudit,
)
from ..metrics import record_outcome

logger = get_logger(__name__)

AuditTableName = Literal["tool_call_audit", "model_invocation_audit", "egress_audit"]
RUNTIME_AUDIT_WRITE_FAILURES_METRIC = "audit_write_failures_total"


class AuditBatcherClosed(RuntimeError):
    """Batcher 已关闭，拒绝新请求。"""


class AuditWriteError(RuntimeError):
    """单个 audit entry 写入失败（显式上抛给对应 caller，不扩散到其他 entry）。"""

    def __init__(self, table: str, entry_id: uuid.UUID, reason: str) -> None:
        self.table = table
        self.entry_id = entry_id
        self.reason = reason
        super().__init__(f"{table} entry {entry_id} failed: {reason}")


@dataclass(frozen=True, slots=True)
class AuditEntry:
    table: AuditTableName
    entry_id: uuid.UUID
    values: Mapping[str, Any]
    conflict_elements: tuple[str, ...]
    conflict_where: str | None = None
    # 条件覆盖：仅当命中原行满足 `update_where` 时，用本次插入值（`excluded`）覆盖
    # `update_columns`，否则按 DO NOTHING 保留原行。用于审核占位行（`PENDING_REVIEW`）
    # 在批准重放后被真实结果覆盖，同时不破坏普通重放的幂等（design §438）。
    update_columns: tuple[str, ...] = ()
    update_where: str | None = None
    # 覆盖时对这些 JSONB 列保留原行的指定子键（原行子键优先于本次新值）再合并。
    preserve_json_keys: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class AuditWriteOutcome:
    entry_id: uuid.UUID
    inserted: bool
    error: Exception | None = None


_TABLE_MODELS: dict[AuditTableName, Any] = {
    "tool_call_audit": ToolCallAudit,
    "model_invocation_audit": ModelInvocationAudit,
    "egress_audit": EgressAudit,
}


def _validate_entries(entries: Sequence[AuditEntry]) -> None:
    if not entries:
        return
    table = entries[0].table
    if table not in _TABLE_MODELS:
        raise ValueError(f"unknown audit table: {table!r}")
    first = entries[0]
    for entry in entries:
        if not isinstance(entry, AuditEntry) or entry.table != table:
            raise ValueError("audit batch entries must share one table")
        if not isinstance(entry.entry_id, uuid.UUID):
            raise ValueError("audit entry_id must be UUID")
        if "id" in entry.values and entry.values["id"] != entry.entry_id:
            raise ValueError("audit entry values.id must equal entry_id")
        if not entry.values:
            raise ValueError("audit entry values must not be empty")
        if (
            entry.update_columns != first.update_columns
            or entry.update_where != first.update_where
            or entry.preserve_json_keys != first.preserve_json_keys
        ):
            raise ValueError("audit batch entries must share one update policy")


def _entry_values(entry: AuditEntry) -> dict[str, Any]:
    values = dict(entry.values)
    values["id"] = entry.entry_id
    return values


def _update_assignment(excluded: Any, entry: AuditEntry) -> dict[str, Any]:
    """条件覆盖的 SET 子句：各列取本次插入值（`excluded`）；指定 JSONB 列保留原行子键。

    `excluded` 指本次尝试插入的该行值，因此多行批量插入时每行各取自己的新值，符合
    "用真实执行结果覆盖占位行"的语义。`preserve_json_keys` 列（如 `diagnostic_json`
    的 `adjudication` 段）在原行已有时优先保留原值，避免清空审核标签。
    """
    preserved = dict(entry.preserve_json_keys)
    assignment: dict[str, Any] = {}
    for column in entry.update_columns:
        new_value = excluded[column]
        if column in preserved:
            key = preserved[column]
            # ON CONFLICT DO UPDATE 的 SET 表达式里引用目标行必须用「表名.列」限定，
            # 且不能带 schema（三段名会报 missing FROM-clause entry）；裸列名又会与
            # `excluded` 的同名列歧义（AmbiguousColumnError）。故用两段限定名。
            prior = sa.literal_column(f"{entry.table}.{column}", JSONB()).op("->")(key)
            # JSONB 列的 Python None 会绑定成 JSONB 标量 `null`（不是 SQL NULL），
            # `coalesce` 认不出来，`null || {...}` 会拼成数组 `[null, {...}]`。
            # 先用 nullif 把 JSONB null 折成 SQL NULL，再 coalesce 成空对象。
            base = sa.func.coalesce(
                sa.func.nullif(new_value, sa.literal(None, type_=JSONB)),
                sa.literal({}, type_=JSONB),
            )
            assignment[column] = sa.case(
                (prior.is_(None), new_value),
                else_=base.op("||")(sa.func.jsonb_build_object(key, prior)),
            )
        else:
            assignment[column] = new_value
    return assignment


async def insert_audit_entries(session: AsyncSession, entries: Sequence[AuditEntry]) -> set[uuid.UUID]:
    """在调用方 session 内按单表批量 `INSERT ... RETURNING id`。

    冲突时：默认 `DO NOTHING`（普通重放保留首次行）；配置了 `update_columns` 的批次则
    `DO UPDATE`，仅当原行满足 `update_where` 时覆盖为本次新值（审核占位行批准后被真实结果覆盖）。
    """
    _validate_entries(entries)
    if not entries:
        return set()
    first = entries[0]
    table = _TABLE_MODELS[first.table]
    insert_stmt = pg_insert(table).values([_entry_values(entry) for entry in entries])
    if first.update_columns:
        statement = insert_stmt.on_conflict_do_update(
            index_elements=list(first.conflict_elements),
            index_where=sa.text(first.conflict_where) if first.conflict_where else None,
            where=sa.text(first.update_where) if first.update_where else None,
            set_=_update_assignment(insert_stmt.excluded, first),
        ).returning(table.id)
    else:
        statement = insert_stmt.on_conflict_do_nothing(
            index_elements=list(first.conflict_elements),
            index_where=sa.text(first.conflict_where) if first.conflict_where else None,
        ).returning(table.id)
    rows = await session.scalars(statement)
    return {row for row in rows}


async def write_audit_entries_in_session(
    session: AsyncSession, entries: Sequence[AuditEntry]
) -> list[AuditWriteOutcome]:
    """同一调用方事务内批写；失败回退单条保存点隔离坏行，返回逐条结果（不 commit）。"""
    _validate_entries(entries)
    if not entries:
        return []
    try:
        async with session.begin_nested():
            inserted = await insert_audit_entries(session, entries)
        return [
            AuditWriteOutcome(entry_id=entry.entry_id, inserted=entry.entry_id in inserted)
            for entry in entries
        ]
    except Exception as batch_error:  # noqa: BLE001 - 显式回退单条隔离
        logger.warning(
            "audit_batch_failed",
            extra={
                "table": entries[0].table,
                "entries": len(entries),
                "error_type": type(batch_error).__name__,
            },
        )
        return [await _write_single_with_savepoint(session, entry) for entry in entries]


async def _write_single_with_savepoint(
    session: AsyncSession, entry: AuditEntry
) -> AuditWriteOutcome:
    try:
        async with session.begin_nested():
            inserted = await insert_audit_entries(session, [entry])
        return AuditWriteOutcome(entry_id=entry.entry_id, inserted=entry.entry_id in inserted)
    except Exception as exc:  # noqa: BLE001 - 坏行显式失败，不扩散
        _record_failure(entry.table, exc)
        return AuditWriteOutcome(entry_id=entry.entry_id, inserted=False, error=exc)


def _record_failure(table: str, exc: Exception) -> None:
    logger.warning(
        "audit_row_failed",
        extra={"table": table, "error_type": type(exc).__name__},
    )
    record_outcome(RUNTIME_AUDIT_WRITE_FAILURES_METRIC, "FAILED", {"table": table})


class AuditBatcher:
    """按审计表进程级微批：只收集已就绪 pending，无人工 linger；有界队列背压。"""

    def __init__(
        self,
        session_factory: SessionFactoryProvider,
        table: AuditTableName,
        *,
        max_batch: int = 64,
        max_pending: int = 256,
    ) -> None:
        if table not in _TABLE_MODELS:
            raise ValueError(f"unknown audit table: {table!r}")
        if not isinstance(max_batch, int) or isinstance(max_batch, bool) or max_batch < 1:
            raise ValueError("max_batch must be positive int")
        if not isinstance(max_pending, int) or isinstance(max_pending, bool) or max_pending < 1:
            raise ValueError("max_pending must be positive int")
        self._session_factory = session_factory
        self._table = table
        self._max_batch = max_batch
        self._max_pending = max_pending
        self._pending: list[tuple[AuditEntry, asyncio.Future[AuditWriteOutcome]]] = []
        self._worker: asyncio.Task[None] | None = None
        self._closed = False
        self._space = asyncio.Event()
        self._space.set()

    @property
    def table(self) -> str:
        return self._table

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    @property
    def closed(self) -> bool:
        return self._closed

    async def submit(self, entry: AuditEntry) -> AuditWriteOutcome:
        if entry.table != self._table:
            raise ValueError("entry table mismatch")
        if self._closed:
            raise AuditBatcherClosed(self._table)
        while len(self._pending) >= self._max_pending:
            if self._closed:
                raise AuditBatcherClosed(self._table)
            self._space.clear()
            await self._space.wait()
        if self._closed:
            raise AuditBatcherClosed(self._table)
        future: asyncio.Future[AuditWriteOutcome] = asyncio.get_running_loop().create_future()
        self._pending.append((entry, future))
        self._ensure_worker()
        return await future

    def _ensure_worker(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(
                self._run(), name=f"audit-batcher:{self._table}"
            )

    async def _run(self) -> None:
        try:
            while self._pending:
                batch = self._pending[: self._max_batch]
                del self._pending[: len(batch)]
                if len(self._pending) < self._max_pending:
                    self._space.set()
                outcomes = await self._write_batch([entry for entry, _ in batch])
                for (entry, future), outcome in zip(batch, outcomes, strict=True):
                    if future.done():
                        continue
                    if outcome.error is not None:
                        error = outcome.error
                        future.set_exception(
                            AuditWriteError(
                                entry.table,
                                entry.entry_id,
                                f"{type(error).__name__}: {error}"[:500],
                            )
                        )
                    else:
                        future.set_result(outcome)
        except Exception as exc:  # noqa: BLE001 - 未预期 worker 故障显式传递给 caller
            logger.error(
                "audit_batcher_worker_failed",
                extra={"table": self._table, "error_type": type(exc).__name__},
            )
            for entry, future in self._pending:
                if not future.done():
                    future.set_exception(AuditWriteError(entry.table, entry.entry_id, type(exc).__name__))
            self._pending.clear()
        finally:
            self._space.set()
            if self._worker is asyncio.current_task():
                self._worker = None

    async def _write_batch(self, entries: list[AuditEntry]) -> list[AuditWriteOutcome]:
        if not entries:
            return []
        try:
            async with self._session_factory()() as session:
                async with session.begin():
                    inserted = await insert_audit_entries(session, entries)
            return [
                AuditWriteOutcome(entry_id=entry.entry_id, inserted=entry.entry_id in inserted)
                for entry in entries
            ]
        except Exception as batch_error:  # noqa: BLE001 - 批失败回退单条独立事务
            logger.warning(
                "audit_batch_commit_failed",
                extra={
                    "table": self._table,
                    "entries": len(entries),
                    "error_type": type(batch_error).__name__,
                },
            )
            return [await self._write_single(entry) for entry in entries]

    async def _write_single(self, entry: AuditEntry) -> AuditWriteOutcome:
        try:
            async with self._session_factory()() as session:
                async with session.begin():
                    inserted = await insert_audit_entries(session, [entry])
            return AuditWriteOutcome(entry_id=entry.entry_id, inserted=entry.entry_id in inserted)
        except Exception as exc:  # noqa: BLE001 - 坏行隔离
            _record_failure(self._table, exc)
            return AuditWriteOutcome(entry_id=entry.entry_id, inserted=False, error=exc)

    async def shutdown(self) -> None:
        self._closed = True
        self._space.set()
        worker = self._worker
        if worker is not None:
            await worker
        # After drain there must be no unresolved futures.
        if self._pending:
            raise RuntimeError("audit batcher shutdown left pending entries")


_PROCESS_BATCHERS: dict[tuple[int, int, str], AuditBatcher] = {}


def get_process_audit_batcher(
    session_factory: SessionFactoryProvider, table: AuditTableName
) -> AuditBatcher:
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    key = (id(session_factory), loop_id, table)
    batcher = _PROCESS_BATCHERS.get(key)
    if batcher is None or batcher.closed:
        batcher = AuditBatcher(session_factory, table)
        _PROCESS_BATCHERS[key] = batcher
    return batcher


async def shutdown_process_audit_batchers(
    session_factory: SessionFactoryProvider | None = None,
) -> None:
    keys = list(_PROCESS_BATCHERS)
    for key in keys:
        if session_factory is not None and key[0] != id(session_factory):
            continue
        batcher = _PROCESS_BATCHERS.pop(key)
        await batcher.shutdown()


__all__ = [
    "RUNTIME_AUDIT_WRITE_FAILURES_METRIC",
    "AuditBatcher",
    "AuditBatcherClosed",
    "AuditEntry",
    "AuditTableName",
    "AuditWriteError",
    "AuditWriteOutcome",
    "get_process_audit_batcher",
    "insert_audit_entries",
    "shutdown_process_audit_batchers",
    "write_audit_entries_in_session",
]
