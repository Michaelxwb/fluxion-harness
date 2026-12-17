"""会话级续跑继承 `effective_risk` 的单元测试。"""

from __future__ import annotations

from typing import Any

from muad_agent_runtime.application.run_effective_risk import inherited_effective_risk


class _FakeSession:
    def __init__(self, value: Any) -> None:
        self.value = value
        self.calls: list[dict[str, Any]] = []

    async def scalar(self, _statement: Any, params: dict[str, Any]) -> Any:
        self.calls.append(params)
        return self.value


async def test_inherited_effective_risk_reads_latest_non_null_of_conversation() -> None:
    session = _FakeSession("high")
    value = await inherited_effective_risk(
        session, tenant_id="tenant-1", conversation_id="conv-1"
    )
    assert value == "high"
    assert session.calls == [{"tenant_id": "tenant-1", "conversation_id": "conv-1"}]


async def test_inherited_effective_risk_returns_none_without_history() -> None:
    session = _FakeSession(None)
    value = await inherited_effective_risk(
        session, tenant_id="tenant-1", conversation_id="conv-empty"
    )
    assert value is None
