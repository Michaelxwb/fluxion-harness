"""回归：审核转人工（COMMAND_REVIEW）恢复前的 preflight 不得抛 NameError。

缺陷来源 a0b66a7b：`RunService._preflight_human_resume` 的 COMMAND_REVIEW 分支引用了
本文件未导入的常量 `INTERRUPT_WAITING`，运行到该分支即 `NameError` → 500 →
被运行时压成笼统的 `COMMON_INTERNAL_ERROR`，用户点"批准"必崩，且测试从未覆盖该分支。

本测试直接执行该分支（DB-free：只桩掉 `database_now`），确保常量可用且返回该中断 id。
"""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

from muad_agent_runtime.application import run_service as rs
from muad_agent_runtime.application.adjudication.card import COMMAND_REVIEW_INTERRUPT


def _review_interrupt(*, status: str = "WAITING", expires_at: datetime | None = None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        interrupt_type=COMMAND_REVIEW_INTERRUPT,
        status=status,
        expires_at=expires_at,
        options_json=None,
        proposal_json=None,
    )


async def _service(monkeypatch, now: datetime):
    async def _db_now(_session):
        return now

    monkeypatch.setattr(rs, "database_now", _db_now)
    service = object.__new__(rs.RunService)
    service._session = None
    return service


async def test_preflight_command_review_waiting_resume_returns_its_id(monkeypatch) -> None:
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    service = await _service(monkeypatch, now)
    interrupt = _review_interrupt()  # WAITING，无过期

    result = await service._preflight_human_resume(
        SimpleNamespace(id=uuid.uuid4()),
        "批准",
        interrupts=[interrupt],
        accept_option_ids=False,
        expected_interrupt_id=interrupt.id,
    )

    # 修复前：求值 `expected.status != INTERRUPT_WAITING` 抛 NameError。
    assert result == interrupt.id
