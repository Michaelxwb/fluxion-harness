"""[B-111] 大结果 Artifact 落盘与引用（真实共享文件系统 + 真实 PostgreSQL）。"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from muad_agent_core.tools import reference_payload as shared_reference_payload
from muad_agent_core.tools.result_budget import derive_tool_result_budget
from muad_agent_runtime.application.attachments.tool_results import (
    ArtifactResultWriter,
    reference_payload,
)
from muad_agent_runtime.infrastructure.db import get_session_factory
from muad_agent_runtime.infrastructure.models.runtime import Artifact, Conversation

TENANT = f"art-{uuid.uuid4()}"
CONV_ID = uuid.uuid4()
RUN_ID = uuid.uuid4()
USER_ID = uuid.uuid4()

#: 预览头尾由冻结压缩配置派生（唯一的阈值来源仍是 schema）。
_PREVIEW = derive_tool_result_budget()


@pytest.fixture()
async def _conversation():
    async with get_session_factory()() as session:
        session.add(
            Conversation(
                id=CONV_ID,
                tenant_id=TENANT,
                user_id=USER_ID,
                agent_id=uuid.uuid4(),
                status="ACTIVE",
                last_seq=0,
            )
        )
        await session.commit()
    yield
    async with get_session_factory()() as session:
        await session.execute(Artifact.__table__.delete().where(Artifact.tenant_id == TENANT))
        await session.execute(Conversation.__table__.delete().where(Conversation.id == CONV_ID))
        await session.commit()


@pytest.fixture()
def writer(tmp_path):
    return ArtifactResultWriter(artifact_root=tmp_path)


def test_reference_payload_keeps_four_keys_and_adds_deterministic_read_hint() -> None:
    reference = {
        "artifact_id": "a1",
        "size": 12,
        "checksum": "sha256:abc",
        "preview": "preview",
    }
    raw = reference_payload(reference)

    assert json.loads(raw) == {
        "artifact": {
            "artifact_id": "a1",
            "size": 12,
            "checksum": "sha256:abc",
            "preview": "preview",
        },
        "read_hint": (
            "需要原文/完整内容时调用 read_attachment(artifact_id, offset, limit)；"
            "每页最多 20000 字符，可用 cursor/offset 分段续读"
        ),
    }
    assert raw == reference_payload(reference)
    assert raw == shared_reference_payload(
        artifact_id="a1", size=12, checksum="sha256:abc", preview="preview"
    )


async def test_b111_large_result_persisted_not_in_prompt(
    writer, _conversation
) -> None:
    """[B-111] 大结果落盘为 Artifact，Prompt 仅收 preview 引用。"""
    result = "x" * 200_000
    ref = await writer.persist_tool_result(
        tenant_id=TENANT,
        conversation_id=CONV_ID,
        run_id=RUN_ID,
        task_id=None,
        tool_call_id="c1",
        tool_name="big_tool",
        result_text=result,
        user_id=USER_ID,
        preview_head_bytes=200,
        preview_tail_bytes=0,
    )
    assert ref["artifact_id"]
    assert ref["preview"].startswith("x" * 200)
    assert "x" * 200_000 not in ref["preview"]
    assert ref["checksum"].startswith("sha256:")

    async with get_session_factory()() as session:
        row = await session.get(Artifact, uuid.UUID(ref["artifact_id"]))
        assert row is not None
        assert row.size == 200_000
        assert row.preview_text == ref["preview"]


async def test_b111_duplicate_run_task_xor_rejected(writer, _conversation) -> None:
    """[B-111] run_id/task_id XOR 违约被拒。"""
    with pytest.raises(ValueError):
        await writer.persist_tool_result(
            tenant_id=TENANT,
            conversation_id=CONV_ID,
            run_id=RUN_ID,
            task_id=uuid.uuid4(),
            tool_call_id="c2",
            tool_name="t",
            result_text="data",
            user_id=USER_ID,
            preview_head_bytes=_PREVIEW.preview_head_bytes,
            preview_tail_bytes=_PREVIEW.preview_tail_bytes,
        )


async def test_b111_db_failure_cleans_file(writer, tmp_path, _conversation) -> None:
    """[B-111] DB 失败时删除本次写入的文件（不留孤儿）。"""
    import sqlalchemy.exc

    class BrokenSession:
        async def execute(self, *a, **k):
            raise sqlalchemy.exc.OperationalError("stmt", {}, Exception("db down"))

        def add(self, *a, **k):
            raise sqlalchemy.exc.OperationalError("stmt", {}, Exception("db down"))

        async def flush(self):
            raise sqlalchemy.exc.OperationalError("stmt", {}, Exception("db down"))

        async def rollback(self):
            pass

        async def commit(self):
            raise sqlalchemy.exc.OperationalError("stmt", {}, Exception("db down"))

    broken_writer = ArtifactResultWriter(artifact_root=tmp_path)
    with pytest.raises(sqlalchemy.exc.OperationalError):
        await broken_writer.persist_tool_result_with_session(
            BrokenSession(),
            tenant_id=TENANT,
            conversation_id=CONV_ID,
            run_id=RUN_ID,
            task_id=None,
            tool_call_id="c3",
            tool_name="t",
            result_text="will fail",
            user_id=USER_ID,
            preview_head_bytes=_PREVIEW.preview_head_bytes,
            preview_tail_bytes=_PREVIEW.preview_tail_bytes,
        )

    files = list(tmp_path.rglob("*"))
    assert not [f for f in files if f.is_file() and f.suffix == ".bin"]


class _AckLostCommitSession:
    def __init__(self, inner: object, *, commit_then_raise: bool) -> None:
        self._inner = inner
        self._commit_then_raise = commit_then_raise

    async def commit(self) -> None:
        if self._commit_then_raise:
            await self._inner.commit()  # type: ignore[attr-defined]
            raise RuntimeError("commit acknowledgement lost")
        raise __import__("sqlalchemy.exc", fromlist=["OperationalError"]).OperationalError(
            "COMMIT", {}, Exception("db down")
        )

    def __getattr__(self, name: str):  # noqa: ANN204
        return getattr(self._inner, name)


async def test_round_commit_ack_lost_after_commit_keeps_files_and_rows(
    writer, tmp_path, _conversation
) -> None:
    async with get_session_factory()() as raw:
        session = _AckLostCommitSession(raw, commit_then_raise=True)
        references = await writer.persist_round_results_with_session(
            session,
            tenant_id=TENANT,
            conversation_id=CONV_ID,
            run_id=RUN_ID,
            task_id=None,
            results=[("ack-1", "t1", "a" * 100), ("ack-2", "t2", "b" * 100)],
            preview_head_bytes=_PREVIEW.preview_head_bytes,
            preview_tail_bytes=_PREVIEW.preview_tail_bytes,
        )
    assert set(references) == {"ack-1", "ack-2"}
    ids = [uuid.UUID(str(ref["artifact_id"])) for ref in references.values()]
    async with get_session_factory()() as session:
        rows = list(await session.scalars(Artifact.__table__.select().where(Artifact.id.in_(ids))))
    assert len(rows) == 2
    assert len(list(tmp_path.rglob("*.bin"))) == 2, "committed batch files must be kept"


async def test_round_commit_absent_preserves_files(
    writer, tmp_path, _conversation
) -> None:
    async with get_session_factory()() as raw:
        session = _AckLostCommitSession(raw, commit_then_raise=False)
        with pytest.raises(Exception, match="db down"):
            await writer.persist_round_results_with_session(
                session,
                tenant_id=TENANT,
                conversation_id=CONV_ID,
                run_id=RUN_ID,
                task_id=None,
                results=[("absent-1", "t1", "a" * 100)],
                preview_head_bytes=_PREVIEW.preview_head_bytes,
                preview_tail_bytes=_PREVIEW.preview_tail_bytes,
            )
    assert len(list(tmp_path.rglob("*.bin"))) == 1, "unconfirmed commit must preserve files"
    async with get_session_factory()() as session:
        rows = list(
            await session.scalars(
                Artifact.__table__.select().where(
                    Artifact.metadata_json["tool_call_id"].astext == "absent-1"
                )
            )
        )
    assert rows == []


async def test_round_commit_unverifiable_keeps_file_and_raises(tmp_path, _conversation) -> None:
    writer = ArtifactResultWriter(artifact_root=tmp_path, session_factory=lambda: None)
    async with get_session_factory()() as raw:
        session = _AckLostCommitSession(raw, commit_then_raise=False)
        with pytest.raises(Exception, match="db down"):
            await writer.persist_tool_result_with_session(
                session,
                tenant_id=TENANT,
                conversation_id=CONV_ID,
                run_id=RUN_ID,
                task_id=None,
                tool_call_id="unverified-1",
                tool_name="t",
                result_text="x" * 100,
                user_id=USER_ID,
                preview_head_bytes=_PREVIEW.preview_head_bytes,
                preview_tail_bytes=_PREVIEW.preview_tail_bytes,
            )
    assert len(list(tmp_path.rglob("*.bin"))) == 1, "unverifiable commit must keep the file"


class _CancelCommitSession:
    def __init__(self, inner: object) -> None:
        self._inner = inner

    async def commit(self) -> None:
        await self._inner.commit()  # type: ignore[attr-defined]
        raise asyncio.CancelledError()

    def __getattr__(self, name: str):  # noqa: ANN204
        return getattr(self._inner, name)


async def test_round_commit_cancelled_after_commit_preserves_files_and_propagates(
    writer, tmp_path, _conversation
) -> None:
    async with get_session_factory()() as raw:
        session = _CancelCommitSession(raw)
        with pytest.raises(asyncio.CancelledError):
            await writer.persist_round_results_with_session(
                session,
                tenant_id=TENANT,
                conversation_id=CONV_ID,
                run_id=RUN_ID,
                task_id=None,
                results=[("cancel-1", "t1", "a" * 100)],
                preview_head_bytes=_PREVIEW.preview_head_bytes,
                preview_tail_bytes=_PREVIEW.preview_tail_bytes,
            )
    assert len(list(tmp_path.rglob("*.bin"))) == 1
    async with get_session_factory()() as session:
        row = await session.scalar(
            Artifact.__table__.select().where(
                Artifact.metadata_json["tool_call_id"].astext == "cancel-1"
            )
        )
    assert row is not None


async def test_tool_result_commit_cancelled_after_commit_preserves_file_and_propagates(
    writer, tmp_path, _conversation
) -> None:
    async with get_session_factory()() as raw:
        session = _CancelCommitSession(raw)
        with pytest.raises(asyncio.CancelledError):
            await writer.persist_tool_result_with_session(
                session,
                tenant_id=TENANT,
                conversation_id=CONV_ID,
                run_id=RUN_ID,
                task_id=None,
                tool_call_id="cancel-single-1",
                tool_name="t",
                result_text="a" * 100,
                user_id=USER_ID,
                preview_head_bytes=_PREVIEW.preview_head_bytes,
                preview_tail_bytes=_PREVIEW.preview_tail_bytes,
            )
    assert len(list(tmp_path.rglob("*.bin"))) == 1
