"""FEAT-06：无人值守标识的契约与持久化字段（运行时入口接线）。

策略层"无人值守命中 review 直接拒绝"由 test_unattended_deny.py 覆盖；这里只锁住
入口接线所需的两处事实：`RunRequest` 默认有人值守、`RunRecord` 有非空默认 false 的列。
"""

from __future__ import annotations

from muad_agent_runtime.infrastructure.models.runtime import RunRecord
from muad_contracts.runtime import RunRequest


def test_run_request_unattended_defaults_false() -> None:
    field = RunRequest.model_fields["unattended"]
    assert field.default is False
    assert field.annotation is bool


def test_run_record_unattended_column_defaults_false() -> None:
    column = RunRecord.__table__.c.unattended
    assert column.nullable is False
    assert "false" in str(column.server_default.arg).lower()
