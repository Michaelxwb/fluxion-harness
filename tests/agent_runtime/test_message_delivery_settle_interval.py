"""投递泵的耗尽结算按低频维护节拍运行，不与每次领取同频。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from muad_agent_runtime.application import message_delivery_pump as pump_module
from muad_agent_runtime.application.message_delivery_pump import MessageDeliveryPump

pytestmark = pytest.mark.unit


class _EmptyResult:
    def scalars(self):
        return iter(())


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def execute(self, statement: object) -> _EmptyResult:
        return _EmptyResult()

    async def commit(self) -> None:
        pass


def _sessions():
    return lambda: _Session()


async def test_settle_runs_at_low_frequency(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[datetime] = []

    async def fake_settle(session: object, *, now: datetime, max_attempts: int) -> int:
        calls.append(now)
        return 0

    start = datetime(2026, 1, 1, tzinfo=UTC)
    times = iter([start, start + timedelta(seconds=1), start + timedelta(seconds=31)])

    async def fake_now(session: object) -> datetime:
        return next(times)

    async def fake_expired(session: object, *, now: datetime, limit: int) -> int:
        return 0

    monkeypatch.setattr(pump_module, "settle_exhausted_deliveries", fake_settle)
    monkeypatch.setattr(pump_module, "settle_expired_deliveries", fake_expired)
    monkeypatch.setattr(pump_module, "database_now", fake_now)
    pump = MessageDeliveryPump(  # type: ignore[arg-type]
        _sessions, None, None, SimpleNamespace(max_attempts=3)
    )

    await pump.claim_due(limit=1)
    await pump.claim_due(limit=1)
    await pump.claim_due(limit=1)

    assert len(calls) == 2
