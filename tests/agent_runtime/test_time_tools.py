"""[TASK-009] `current_time` 工具：给 Agent 一个可信、带 IANA 时区的时间基准。

**为什么需要**：模型不知道"现在几点"，而 `create_schedule` 要判断 CRON/ONCE 与"下次何时"、
用户也常说"明天早上 9 点" —— 没有时间基准这些判断只能靠猜。
**为什么必须带 IANA 时区标识**：只有偏移量（`+08:00`）在跨夏令时/跨地区时不可靠，而调度侧的
时区口径就是 IANA 名（`harness-time#RULE-time-001`）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from muad_agent_core.prompt.unattended import resolve_zone
from muad_agent_core.tools import ToolCall, ToolError, ToolRegistry
from muad_agent_tools.shared.time_tools import (
    CURRENT_TIME_TOOL,
    TimeToolSet,
)

#: 注入的固定时刻（UTC 01:30 == 亚洲/上海 09:30）
FIXED_INSTANT = datetime(2026, 10, 2, 1, 30, 0, tzinfo=UTC)


def _registry_for(zone_name: str) -> ToolRegistry:
    registry = ToolRegistry()
    TimeToolSet(zone=ZoneInfo(zone_name), clock=lambda: FIXED_INSTANT).register(registry)
    return registry


async def _call(tool_set_registry: ToolRegistry, call_id: str = "call-1") -> dict:
    import json

    definition = tool_set_registry.get(CURRENT_TIME_TOOL)
    assert definition.handler is not None, "current_time 必须注册处理器"
    result = await definition.handler(
        {}, call=ToolCall(call_id=call_id, name=CURRENT_TIME_TOOL)
    )
    return json.loads(result.content)


async def test_b08_current_time_returns_injected_instant_with_iana_zone() -> None:
    """B-08：注入已知固定时刻 → 返回该时刻，且带 IANA 时区标识（非裸 UTC 字符串）。

    真实边界：注入固定时钟；**不 mock 被测函数本身** —— 格式化与换算是真实执行的。
    """
    result = await _call(_registry_for("Asia/Shanghai"))

    # 固定时刻 + 真实换算：UTC 01:30 → 亚洲/上海 09:30
    assert result["now"].startswith("2026-10-02T09:30:00"), f"未按注入时刻换算：{result}"
    assert result["timezone"] == "Asia/Shanghai"
    assert result["local_date"] == "2026-10-02"
    assert result["weekday"] == "FRIDAY"
    assert result["is_workday"] is False  # 2026-10-02 国庆假期
    assert result["calendar_region"] == "CN"
    assert result["calendar_available"] is True


async def test_b08_same_instant_renders_per_zone() -> None:
    """同一注入时刻在不同时区应给出不同本地表示 —— 证明时区真的参与换算。"""
    shanghai = await _call(_registry_for("Asia/Shanghai"))
    utc = await _call(_registry_for("UTC"))

    assert "T09:30:00" in shanghai["now"]
    assert "T01:30:00" in utc["now"]
    assert shanghai["now"] != utc["now"]


def test_b08_invalid_zone_is_rejected() -> None:
    """非法 IANA 时区必须显式报错，不得静默回退到某个默认时区。"""
    with pytest.raises(ValueError):
        resolve_zone("Not/AZone")


@pytest.mark.parametrize(
    ("arguments", "expected", "zone"),
    [
        ({"datetime": "2026-12-11T18:25:20+00:00"}, "2026-12-12T02:25:20+08:00", "Asia/Shanghai"),
        (
            {"datetime": "2026-11-01T05:30:00Z", "timezone": "America/New_York"},
            "2026-11-01T01:30:00-04:00", "America/New_York",
        ),
        (
            {"datetime": "2026-11-01T06:30:00Z", "timezone": "America/New_York"},
            "2026-11-01T01:30:00-05:00", "America/New_York",
        ),
    ],
)
async def test_convert_instant(arguments: dict[str, str], expected: str, zone: str) -> None:
    import json

    tool = _registry_for("Asia/Shanghai").get(CURRENT_TIME_TOOL)
    result = await tool.handler(arguments, call=ToolCall(call_id="c", name=CURRENT_TIME_TOOL))
    payload = json.loads(result.content)
    assert payload["datetime"] == expected and payload["timezone"] == zone
    assert payload["epoch_ms"] == int(datetime.fromisoformat(expected).timestamp() * 1000)


@pytest.mark.parametrize(("value", "milliseconds"), [
    ("2026-12-11T09:00:00+08:00", 1796950800000),
    ("2026-12-12T09:00:00+08:00", 1797037200000),
    ("1969-12-31T23:59:59.999999Z", -1),
])
async def test_query_window_milliseconds(value: str, milliseconds: int) -> None:
    import json

    tool = _registry_for("Asia/Shanghai").get(CURRENT_TIME_TOOL)
    result = await tool.handler({"datetime": value}, call=ToolCall(call_id="c", name=CURRENT_TIME_TOOL))
    assert json.loads(result.content)["epoch_ms"] == milliseconds


@pytest.mark.parametrize("arguments", [
    {"datetime": "2026-11-01T01:30:00"},
    {"datetime": "invalid"},
    {"datetime": "2026-11-01T01:30:00Z", "timezone": "Not/AZone"},
    {"timezone": "UTC"},
])
async def test_convert_rejects_ambiguous_or_invalid_input(arguments: dict[str, str]) -> None:
    tool = _registry_for("Asia/Shanghai").get(CURRENT_TIME_TOOL)
    with pytest.raises(ToolError) as error:
        await tool.handler(arguments, call=ToolCall(call_id="c", name=CURRENT_TIME_TOOL))
    assert error.value.code == "COMMON_VALIDATION_ERROR"
