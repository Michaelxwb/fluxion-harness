"""TASK-015: MemoryCandidateCache has no TTL; scope writes are visible on the next read."""

from __future__ import annotations

import uuid

import pytest
from muad_agent_runtime.application.memory_cache import MemoryCandidateCache
from muad_agent_runtime.application.memory_queries import MemoryQueries, MemoryReadScope
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.agent_runtime.memory_redesign_write_support import (
    command,
    context,
    upsert,
    writer,
)

pytestmark = pytest.mark.integration


async def test_memory_cache_reads_scope_revision_without_ttl(async_tool_database) -> None:
    ctx = context()
    service = writer(async_tool_database)
    await service.execute(ctx, command(upsert(value="blue")))
    factory = async_sessionmaker(async_tool_database, expire_on_commit=False)
    reader = MemoryCandidateCache(
        MemoryQueries(factory),
        scope=MemoryReadScope(tenant_id=ctx.tenant_id, user_id=ctx.user_id),
        run_id=uuid.uuid4(),
    )
    first = await reader.read_for_injection(max_items=6, max_bytes=2048)
    assert first is not None and first.revision == 1
    assert first.legacy_rows[0].record.content.value == "blue"

    await service.execute(ctx, command(upsert(value="green", expected=1)))
    second = await reader.read_for_injection(max_items=6, max_bytes=2048)
    assert second is not None and second.revision == 2
    assert second.legacy_rows[0].record.content.value == "green"
    assert reader.cached_revision == 2

    await service.execute(ctx, command(upsert(value="red", expected=2)))
    third = await reader.read_for_injection(max_items=6, max_bytes=2048)
    assert third is not None and third.revision == 3
    assert third.legacy_rows[0].record.content.value == "red"
