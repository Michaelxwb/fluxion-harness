"""TASK-006: late materialization discards uncommitted files and keeps lock order."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from muad_agent_runtime.application.async_tools.materialization import (
    materialize_late_results,
)
from muad_agent_runtime.application.attachments.tool_results import ArtifactResultWriter
from muad_agent_runtime.infrastructure.models.async_tools import ToolResultInbox
from muad_agent_runtime.infrastructure.models.runtime import (
    Artifact,
    CanonicalEvent,
    Conversation,
    RunRecord,
)
from muad_contracts import RunStatus
from sqlalchemy import func, select

from tests.async_tool_continuations import operation, receipt, running_source

pytestmark = pytest.mark.integration

LARGE_RESULT = {"late": "x" * 9000}


async def _late_with_large_payload(async_tool_database):
    factory, context, skill, run, _ = await running_source(async_tool_database)
    op = await operation(factory, context, skill)
    async with factory() as session, session.begin():
        row = await session.get(RunRecord, run.id)
        assert row is not None
        row.status = RunStatus.COMPLETED
        row.end_time = datetime.now(UTC)
    await receipt(factory, run, op, LARGE_RESULT)
    return factory, run


def _files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()]


class _RecordingWriter(ArtifactResultWriter):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.discarded = 0

    async def discard_prepared(self, prepared) -> None:  # noqa: ANN001
        self.discarded += len(prepared.rows)
        await super().discard_prepared(prepared)


async def test_zero_commit_discards_prepared_files(
    async_tool_database, tmp_path, monkeypatch
) -> None:
    from muad_agent_runtime.application.async_tools import materialization

    factory, run = await _late_with_large_payload(async_tool_database)
    groups = await materialization._late_batch(factory, 16)
    async with factory() as session, session.begin():
        conversation = await session.get(Conversation, run.conversation_id)
        assert conversation is not None
        conversation.is_deleted = True

    async def stale_batch(_factory, _limit):  # noqa: ANN001
        return groups

    monkeypatch.setattr(materialization, "_late_batch", stale_batch)
    writer = _RecordingWriter(tmp_path)

    assert await materialize_late_results(factory, writer=writer) == 0

    assert writer.discarded == 1
    assert _files(tmp_path) == []


async def test_concurrent_materializers_leave_no_loser_files(
    async_tool_database, tmp_path
) -> None:
    factory, run = await _late_with_large_payload(async_tool_database)
    writers = [_RecordingWriter(tmp_path), _RecordingWriter(tmp_path)]

    results = await asyncio.wait_for(
        asyncio.gather(
            *(materialize_late_results(factory, writer=writer) for writer in writers)
        ),
        timeout=30,
    )

    assert sum(results) == 1
    assert sum(writer.discarded for writer in writers) == 1
    assert len(_files(tmp_path)) == 1
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Artifact)) == 1
        assert (
            await session.scalar(
                select(func.count())
                .select_from(CanonicalEvent)
                .where(CanonicalEvent.event_type == "BACKGROUND_RESULT")
            )
            == 1
        )
        inbox = await session.scalar(select(ToolResultInbox))
        assert inbox is not None and inbox.materialized
