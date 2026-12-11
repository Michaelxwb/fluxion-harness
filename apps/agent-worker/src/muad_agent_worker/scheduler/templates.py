"""Schedule `input_template` 的受控动态变量（设计 §3.3.1 `input_template_json`）。

只支持白名单变量，按 Schedule 的 IANA 时区、以本次 `scheduled_fire_time` 为基准渲染：

- `{{fire_date}}`：触发日（YYYY-MM-DD）
- `{{previous_day}}`：触发日前一天（YYYY-MM-DD）
- `{{previous_workday}}`：触发日前一个工作日（YYYY-MM-DD，周末/法定节假日按日历跳过）
- `{{fire_time}}`：触发时刻（本地 ISO8601，含偏移）

只在字符串值内替换；未知变量在创建/更新时即拒绝，不在触发时静默留空。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from muad_agent_core.calendar import CalendarUnavailable, WorkdayCalendar
from muad_api import AppError
from muad_api.error_codes import ErrorCode

VARIABLE_PATTERN = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
ALLOWED_VARIABLES = frozenset({"fire_date", "previous_day", "previous_workday", "fire_time"})


def _walk(value: Any, transform: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return transform(value)
    if isinstance(value, dict):
        return {key: _walk(item, transform) for key, item in value.items()}
    if isinstance(value, list):
        return [_walk(item, transform) for item in value]
    return value


def _check(text: str) -> str:
    unknown = {name for name in VARIABLE_PATTERN.findall(text) if name not in ALLOWED_VARIABLES}
    if unknown:
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    return text


def validate_input_template(template: dict[str, Any]) -> None:
    _walk(template, _check)


def validate_prompt_template(prompt: str) -> None:
    """AgentTurn prompt 与 Skill 模板同一变量白名单；未知变量在草稿/准入即拒绝。"""
    _check(prompt)


def prompt_window(
    prompt: str, fire_at: datetime, timezone: str, workday_calendar: str = "CN"
) -> dict[str, Any]:
    """按 prompt 实际引用的时间变量冻结 DAY 窗口；周一 `previous_workday` 为 -3。"""
    used = set(VARIABLE_PATTERN.findall(prompt))
    if "previous_workday" in used:
        local = fire_at.astimezone(ZoneInfo(timezone))
        try:
            previous = WorkdayCalendar(workday_calendar).previous_workday(local.date())
        except CalendarUnavailable as exc:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from exc
        return {"kind": "DAY", "offset": (previous - local.date()).days}
    return {"kind": "DAY", "offset": -1 if "previous_day" in used else 0}


def template_variables(
    fire_at: datetime,
    timezone: str,
    workday_calendar: str = "CN",
    *,
    used: set[str] | None = None,
) -> dict[str, str]:
    local = fire_at.astimezone(ZoneInfo(timezone))
    variables = {
        "fire_date": local.date().isoformat(),
        "previous_day": (local.date() - timedelta(days=1)).isoformat(),
        "fire_time": local.isoformat(),
    }
    if used is None or "previous_workday" in used:
        try:
            variables["previous_workday"] = WorkdayCalendar(
                workday_calendar
            ).previous_workday(local.date()).isoformat()
        except CalendarUnavailable as exc:
            raise AppError(ErrorCode.COMMON_VALIDATION_ERROR) from exc
    return variables


def _template_names(value: Any) -> set[str]:
    if isinstance(value, str):
        return set(VARIABLE_PATTERN.findall(value))
    if isinstance(value, Mapping):
        names: set[str] = set()
        for item in value.values():
            names.update(_template_names(item))
        return names
    if isinstance(value, list | tuple):
        names = set()
        for item in value:
            names.update(_template_names(item))
        return names
    return set()


def render_input_template(
    template: dict[str, Any], fire_at: datetime, timezone: str, workday_calendar: str = "CN"
) -> dict[str, Any]:
    variables = template_variables(
        fire_at, timezone, workday_calendar, used=_template_names(template)
    )

    def substitute(text: str) -> str:
        return VARIABLE_PATTERN.sub(lambda match: variables.get(match.group(1), match.group(0)), text)

    rendered = _walk(template, substitute)
    if not isinstance(rendered, dict):
        raise AppError(ErrorCode.COMMON_VALIDATION_ERROR)
    return rendered


def render_argv(
    argv: list[str], fire_at: datetime, timezone: str, workday_calendar: str = "CN"
) -> list[str]:
    """`argv` 的时间变量与 stdin 模板同口径渲染；参数边界保持不变。"""
    used: set[str] = set()
    for argument in argv:
        used.update(VARIABLE_PATTERN.findall(argument))
    variables = template_variables(
        fire_at, timezone, workday_calendar, used=used
    )
    return [
        VARIABLE_PATTERN.sub(lambda match: variables.get(match.group(1), match.group(0)), argument)
        for argument in argv
    ]
