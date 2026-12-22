"""TASK-004：Run effective_risk 前向/粘性抬升（只升不降、幂等、high 优先）。"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from muad_agent_runtime.application.run_effective_risk import (
    next_effective_risk,
    raise_effective_risk,
)

from tests.async_tool_datastores import async_tool_datastore as async_tool_datastore  # noqa: F401

# ---------------------------------------------------------------------------
# 纯逻辑：next_effective_risk 与 SQL CASE 等价矩阵
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("current", "skill_risk", "expected"),
    [
        # 首次抬升：normal 起步；high 起步
        (None, "normal", "normal"),
        (None, "high", "high"),
        # 只升不降：已 high 后任何输入都不降
        ("high", "normal", "high"),
        ("high", "high", "high"),
        ("high", None, "high"),
        # 从 normal 升 high
        ("normal", "high", "high"),
        ("normal", "normal", "normal"),
        # 风险缺失/非法 → fail-safe high（A 维度）
        ("normal", None, "high"),
        (None, None, "high"),
        ("normal", "banana", "high"),
    ],
)
def test_next_effective_risk_is_monotonic(current: str | None, skill_risk: str | None, expected: str) -> None:
    assert next_effective_risk(current, skill_risk) == expected


# ---------------------------------------------------------------------------
# SQL 形状：显式 CASE，禁止 GREATEST（text 字典序会把 high 压成 normal）
# ---------------------------------------------------------------------------


class _FakeSession:
    def __init__(self, returned: str | None) -> None:
        self.returned = returned
        self.statement: Any = None
        self.params: dict[str, Any] | None = None

    async def scalar(self, statement: Any, params: dict[str, Any]) -> str | None:
        self.statement = statement
        self.params = params
        return self.returned


async def test_raise_effective_risk_uses_case_not_greatest_and_normalizes_risk() -> None:
    session = _FakeSession("high")
    run_id = uuid.uuid4()
    value = await raise_effective_risk(session, run_id, None, tenant_id="tenant-1")
    assert value == "high"
    sql = str(session.statement)
    assert "CASE" in sql
    assert "'high'" in sql
    assert "GREATEST" not in sql.upper()
    # F2：抬升 SQL 带 tenant 作用域（防御纵深，与 worker 共用同一常量）。
    assert "tenant_id = :tenant_id" in sql
    assert session.params == {"run_id": run_id, "risk": "high", "tenant_id": "tenant-1"}


async def test_raise_effective_risk_raises_when_run_missing() -> None:
    session = _FakeSession(None)
    with pytest.raises(LookupError):
        await raise_effective_risk(session, uuid.uuid4(), "normal", tenant_id="tenant-1")


# ---------------------------------------------------------------------------
# 集成：真实 PostgreSQL 的只升不降语义（无 DATABASE_URL 时跳过）
# ---------------------------------------------------------------------------

_requires_db = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not configured; run under CI/make acceptance",
)


@_requires_db
async def test_raise_effective_risk_persists_high_and_never_lowers(
    async_tool_datastore: dict[str, str],
) -> None:
    from muad_agent_runtime.infrastructure.models.runtime import (
        Conversation,
        RunRecord,
        RunStatus,
    )
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(async_tool_datastore["database_url"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = f"effective-risk-{uuid.uuid4().hex[:8]}"
    user_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    run_id = uuid.uuid4()
    try:
        async with factory() as session:
            session.add(
                Conversation(
                    id=conversation_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    agent_id=uuid.uuid4(),
                )
            )
            await session.flush()
            session.add(
                RunRecord(
                    id=run_id,
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    agent_id=uuid.uuid4(),
                    status=RunStatus.RUNNING,
                    input_text="effective risk",
                    trace_id=uuid.uuid4().hex,
                    lease_owner="effective-risk-test",
                    execution_epoch=0,
                    lease_until=datetime.now(UTC) + timedelta(seconds=300),
                )
            )
            await session.commit()

        async with factory() as session:
            assert (
                await raise_effective_risk(session, run_id, "normal", tenant_id=tenant_id)
                == "normal"
            )
            assert (
                await raise_effective_risk(session, run_id, "high", tenant_id=tenant_id)
                == "high"
            )
            await session.commit()

        # 再次用 normal 调用：不得降级（只升不降）。
        async with factory() as session:
            assert (
                await raise_effective_risk(session, run_id, "normal", tenant_id=tenant_id)
                == "high"
            )
            await session.commit()

        async with factory() as session:
            stored = await session.scalar(
                sa.text("SELECT effective_risk FROM runtime.run_record WHERE id = :id"),
                {"id": run_id},
            )
        assert stored == "high"
    finally:
        await engine.dispose()
