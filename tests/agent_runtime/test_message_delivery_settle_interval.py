"""投递泵的耗尽结算按低频维护节拍运行，不与每次领取同频。"""

from __future__ import annotations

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
    calls: list[int] = []
    times = iter([100.0, 101.0, 131.0])

    async def fake_settle(session: object, *, max_attempts: int) -> int:
        calls.append(max_attempts)
        return 0

    async def fake_expired(session: object, *, limit: int) -> int:
        return 0

    monkeypatch.setattr(pump_module, "settle_exhausted_deliveries", fake_settle)
    monkeypatch.setattr(pump_module, "settle_expired_deliveries", fake_expired)
    monkeypatch.setattr(pump_module, "_monotonic", lambda: next(times))
    pump = MessageDeliveryPump(  # type: ignore[arg-type]
        _sessions, None, None, SimpleNamespace(max_attempts=3)
    )

    await pump.claim_due(limit=1)
    await pump.claim_due(limit=1)
    await pump.claim_due(limit=1)

    assert calls == [3, 3]
