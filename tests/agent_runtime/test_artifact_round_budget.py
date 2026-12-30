"""[B-02] 工具结果的整轮批次预算与共享产物落盘原语（FEAT-02）。

真实边界：整轮选取是**纯函数**（`select_round_persists`）；落盘侧以真实临时产物根 + 真实
文件系统取证（不可变写、整批回滚、头尾预览）。
"""

from __future__ import annotations

import asyncio
import pathlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_core.tools.result_budget import (
    RoundCandidate,
    derive_tool_result_budget,
    preview_head_tail,
    select_round_persists,
)
from muad_agent_runtime.application.attachments import immutable_store
from muad_agent_runtime.application.attachments.tool_results import ArtifactResultWriter
from muad_agent_runtime.infrastructure.db import SessionFactory, get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Artifact

from agent_runtime.conftest import TenantContext

TENANT = "test-round-budget"
RUN_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
CONVERSATION_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")

#: 预览头尾字节只从 schema 取（TASK-011 收敛：源码里不再有第二套默认常量）。
_PREVIEW = derive_tool_result_budget()


def _select(sizes: dict[str, int], *, threshold: int = 8192, budget: int = 200_000) -> tuple[str, ...]:
    return select_round_persists(
        [RoundCandidate(tool_call_id=key, size_bytes=value) for key, value in sizes.items()],
        persist_threshold_bytes=threshold,
        round_budget_bytes=budget,
    )


def test_b02_single_item_over_threshold_is_always_persisted() -> None:
    assert _select({"a": 8193}) == ("a",)


def test_b02_threshold_boundary_is_strict() -> None:
    """严格大于：恰好等于阈值**不**落盘（RULE-02 的边界口径）。"""
    assert _select({"a": 8192}) == ()


def test_b02_within_round_budget_persists_nothing() -> None:
    assert _select({"a": 1000, "b": 2000, "c": 3000}, budget=6000) == ()


def test_b02_round_budget_persists_largest_first_and_stops_in_budget() -> None:
    sizes = {"a": 5000, "b": 4000, "c": 3000, "d": 1000}
    assert sum(sizes.values()) == 13_000
    # 预算 6000：合计 13000 > 6000 ⇒ 先落最大的一批，一进预算就停。
    assert _select(sizes, budget=6000) == ("a", "b")  # 13000-5000-4000 = 4000 ≤ 6000
    assert _select(sizes, budget=9000) == ("a",)
    assert _select(sizes, budget=12_999) == ("a",)


def test_b02_over_threshold_items_come_first_and_are_never_second_guessed() -> None:
    sizes = {"big-1": 9000, "big-2": 20_000, "small": 3000}
    # 两条超阈值必落盘；剩余 3000 ≤ 200000 ⇒ 不再补落。
    assert _select(sizes) == ("big-1", "big-2")


def test_b02_selection_is_deterministic_on_equal_sizes() -> None:
    assert _select({"b": 5000, "a": 5000, "c": 5000}, budget=2000) == ("a", "b", "c")
    assert _select({"c": 5000, "b": 5000, "a": 5000}, budget=2000) == ("a", "b", "c")


def test_b02_oversized_round_never_drops_below_budget_when_it_cannot() -> None:
    """即使把能落的都落完仍超预算，也只能到此为止——**不得**越界去动未选中的结果。"""
    assert _select({"a": 3000, "b": 3000}, budget=0) == ("a", "b")


# ---- 头尾预览 ----


def test_b02_preview_keeps_head_and_tail() -> None:
    text = "头" * 100 + "中" * 100 + "尾" * 100
    preview = preview_head_tail(text, head_bytes=300, tail_bytes=300)
    assert preview == "头" * 100 + "\n…（中间 300 字节已省略）…\n" + "尾" * 100


def test_b02_preview_is_byte_based_and_never_splits_a_character() -> None:
    text = "中" * 100  # 300 字节
    preview = preview_head_tail(text, head_bytes=10, tail_bytes=10)
    assert preview == "中中中\n…（中间 282 字节已省略）…\n中中中"


def test_b02_preview_returns_text_verbatim_when_it_fits() -> None:
    assert preview_head_tail("短文本", head_bytes=2000, tail_bytes=2000) == "短文本"


# ---- 不可变写 + 整批回滚 ----


class _StubSession:
    """只实现落盘路径真正用到的两个方法。

    `fail_after` 控制第几次 `commit` 起失败，`fail_on_add` 控制第几次插行起失败 —— 整批现在
    **只在最后提交一次**，所以"中途失败"要用插行那一条腿来注入。
    """

    def __init__(
        self, *, fail_after: int | None = None, fail_on_add: int | None = None
    ) -> None:
        self.commits = 0
        self.adds = 0
        self._fail_after = fail_after
        self._fail_on_add = fail_on_add

    def add(self, row: Any) -> None:
        self.adds += 1
        if self._fail_on_add is not None and self.adds >= self._fail_on_add:
            raise RuntimeError("db down")

    async def commit(self) -> None:
        self.commits += 1
        if self._fail_after is not None and self.commits >= self._fail_after:
            raise RuntimeError("db down")


async def _persist(writer: ArtifactResultWriter, session: Any, text: str = "x" * 100) -> dict[str, Any]:
    return await writer.persist_tool_result_with_session(
        session,
        tenant_id=TENANT,
        conversation_id=CONVERSATION_ID,
        run_id=RUN_ID,
        task_id=None,
        tool_call_id="call-1",
        tool_name="t",
        result_text=text,
        user_id=uuid.uuid4(),
        preview_head_bytes=_PREVIEW.preview_head_bytes,
        preview_tail_bytes=_PREVIEW.preview_tail_bytes,
    )


async def test_rule_artifact_write_is_immutable(tmp_path: Path) -> None:
    """同 `storage_key` 二次写入必须抛 `FileExistsError`（RULE-skill-001），不得静默覆盖。"""
    writer = ArtifactResultWriter(tmp_path, session_factory=None)
    target = tmp_path / "tools/t/x/y/result.bin"
    writer._write_immutable(target, b"first")

    with pytest.raises(FileExistsError):
        writer._write_immutable(target, b"second")
    assert target.read_bytes() == b"first", "既有产物必须一字不动"


async def test_rule_artifact_write_is_atomic_under_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发写同一个键：**只有一个赢家**，另一个明确失败——不得两边都"成功"（2026-10-06）。

    这条走的是共享原语 `publish_if_absent`（`os.link` 原子判定）：此前的实现是
    `path.exists()` 再 `os.replace`，两个写者都能通过检查、都能返回成功，后者静默覆盖前者
    （网关那处正是因此产出过"两次 persist 都成功、内容只剩一份、checksum 对不上"）。
    """
    writer = ArtifactResultWriter(tmp_path, session_factory=None)
    target = tmp_path / "tools/t/x/y/result.bin"
    barrier = threading.Barrier(2)
    original = immutable_store.publish_if_absent

    def synchronized(path: pathlib.Path, data: bytes) -> None:
        barrier.wait(timeout=5)
        original(path, data)

    monkeypatch.setattr(immutable_store, "publish_if_absent", synchronized)
    outcomes: list[object] = []

    def attempt(data: bytes) -> None:
        try:
            writer._write_immutable(target, data)
            outcomes.append(data)
        except FileExistsError as exc:
            outcomes.append(exc)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(attempt, [b"first", b"second"]))

    winners = [item for item in outcomes if not isinstance(item, FileExistsError)]
    assert len(winners) == 1, outcomes
    assert target.read_bytes() == winners[0], "磁盘内容必须就是赢家写的那份"


async def test_db_failure_removes_the_written_file(tmp_path: Path) -> None:
    writer = ArtifactResultWriter(tmp_path, session_factory=None)
    with pytest.raises(RuntimeError):
        await _persist(writer, _StubSession(fail_on_add=1))
    assert list(tmp_path.rglob("*.bin")) == [], "提交前失败必须清掉已写文件，不留孤儿"


async def test_round_batch_rolls_back_every_file_it_wrote(tmp_path: Path) -> None:
    """整批第 2 条失败 ⇒ 第 1 条已写的文件也要回滚，且**一行都不提交**，不留半批。

    提交口径是整批一次（不是逐条）：逐条提交时文件回滚了、行还留在库里指向已删文件，
    "整批回滚"名不副实。
    """
    writer = ArtifactResultWriter(tmp_path, session_factory=None)
    session = _StubSession(fail_on_add=2)
    with pytest.raises(RuntimeError):
        await writer.persist_round_results_with_session(
            session,
            tenant_id=TENANT,
            conversation_id=CONVERSATION_ID,
            run_id=RUN_ID,
            task_id=None,
            results=[("call-1", "t1", "a" * 100), ("call-2", "t2", "b" * 100)],
            preview_head_bytes=_PREVIEW.preview_head_bytes,
            preview_tail_bytes=_PREVIEW.preview_tail_bytes,
        )
    assert session.adds == 2, "确实写到了第 2 条才失败（否则本用例空转）"
    assert session.commits == 0, "中途失败 ⇒ 一行都不该提交"
    assert list(tmp_path.rglob("*.bin")) == [], "半批产物必须被清掉"


async def test_round_batch_persists_every_selected_result(tmp_path: Path) -> None:
    writer = ArtifactResultWriter(tmp_path, session_factory=None)
    session = _StubSession()
    references = await writer.persist_round_results_with_session(
        session,
        tenant_id=TENANT,
        conversation_id=CONVERSATION_ID,
        run_id=RUN_ID,
        task_id=None,
        results=[("call-1", "t1", "a" * 100), ("call-2", "t2", "b" * 100)],
        preview_head_bytes=_PREVIEW.preview_head_bytes,
        preview_tail_bytes=_PREVIEW.preview_tail_bytes,
    )
    assert set(references) == {"call-1", "call-2"}
    assert len(list(tmp_path.rglob("*.bin"))) == 2
    for key in ("call-1", "call-2"):
        assert references[key]["storage_key"].startswith(f"tools/{TENANT}/"), "产物前缀不得复用 skills/"


@pytest.mark.parametrize("cancel", [False, True])
async def test_prepare_failure_discards_only_current_batch(
    cancel: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = ArtifactResultWriter(tmp_path)
    existing = tmp_path / "existing.bin"
    writer._write_immutable(existing, b"prior")
    write = writer._write_immutable
    loop = asyncio.get_running_loop()

    def interrupt_second(path: Path, data: bytes) -> None:
        if data == b"second":
            if not cancel:
                raise OSError("write failed")
            loop.call_soon_threadsafe(pending.cancel)
        write(path, data)

    monkeypatch.setattr(writer, "_write_immutable", interrupt_second)
    pending = asyncio.create_task(writer.prepare_round(
        tenant_id=TENANT, conversation_id=CONVERSATION_ID, run_id=RUN_ID,
        results=[("a", "echo", "first"), ("b", "echo", "second")],
        preview_head_bytes=1, preview_tail_bytes=1,
    ))
    with pytest.raises(asyncio.CancelledError if cancel else OSError):
        await pending
    assert list(tmp_path.rglob("*.bin")) == [existing]
    assert existing.read_bytes() == b"prior"


@pytest.mark.parametrize("fault", ["lost", "uncommitted", "cancel"])
async def test_round_commit_checks_original_references_in_an_independent_session(
    tenant: TenantContext, tmp_path: Path, fault: str, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checks = 0

    def verification_factory() -> SessionFactory:
        nonlocal checks
        checks += 1
        return get_session_factory()

    writer = ArtifactResultWriter(tmp_path, session_factory=verification_factory)
    async with get_session_factory()() as session:
        commit = session.commit

        async def ambiguous_commit() -> None:
            if fault == "uncommitted":
                await session.flush()
            else:
                await commit()
            if fault == "cancel":
                raise asyncio.CancelledError
            raise RuntimeError("ack lost")

        monkeypatch.setattr(session, "commit", ambiguous_commit)
        batch = writer.persist_round_results_with_session(
            session, tenant_id=tenant.tenant_id, conversation_id=CONVERSATION_ID, run_id=RUN_ID,
            task_id=None, results=[("a", "echo", "first"), ("b", "echo", "second")],
            preview_head_bytes=1, preview_tail_bytes=1,
        )
        if fault == "lost":
            refs = await batch
        else:
            with pytest.raises(asyncio.CancelledError if fault == "cancel" else RuntimeError):
                await batch
    assert checks == 1
    assert sorted(f.read_bytes() for f in tmp_path.rglob("*.bin")) == [b"first", b"second"]
    async with get_session_factory()() as reader:
        rows = list(await reader.scalars(sa.select(Artifact).where(Artifact.tenant_id == tenant.tenant_id)))
    if fault == "uncommitted":
        assert not rows
        warning, = [r for r in caplog.records if r.message == "tool_result_commit_unverified"]
        assert warning.verification == "absent" and warning.artifact_count == 2
        return
    assert len(rows) == 2
    if fault == "lost":
        for row in rows:
            ref = refs[row.metadata_json["tool_call_id"]]
            assert (ref["artifact_id"], ref["storage_key"]) == (str(row.id), row.storage_key)
