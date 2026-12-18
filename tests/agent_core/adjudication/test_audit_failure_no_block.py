"""审计写失败不阻断裁决：safe_write_audit 吞异常、回调告警、返回 False。"""

from __future__ import annotations

from muad_agent_runtime.application.adjudication import safe_write_audit


def test_success_returns_true() -> None:
    wrote: list[str] = []
    assert safe_write_audit(lambda: wrote.append("ok")) is True
    assert wrote == ["ok"]


def test_failure_is_swallowed_and_reported() -> None:
    errors: list[BaseException] = []

    def _boom() -> None:
        raise RuntimeError("db down")

    assert safe_write_audit(_boom, on_error=errors.append) is False
    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)


def test_failure_without_callback_does_not_raise() -> None:
    def _boom() -> None:
        raise RuntimeError("db down")

    assert safe_write_audit(_boom) is False
