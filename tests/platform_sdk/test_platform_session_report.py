"""平台会话最后报告的纯逻辑契约：顺序、三态可用性与安全投影。"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from muad_platform_sdk.skill_access import PlatformAttempt, PlatformSessionReport, failed_platform_keys

pytestmark = pytest.mark.unit


def _ok(key: str) -> PlatformAttempt:
    return PlatformAttempt(
        key=key,
        name=key,
        authentication="session",
        available=True,
        expires_at=datetime(2026, 11, 20, 10, 0, tzinfo=UTC),
    )


def test_only_explicit_unavailability_is_a_failure() -> None:
    item = {"key": "b", "available": False}
    rows = [None, {}, {"key": "c", "available": 0}, item, {"key": "a", "available": False}, item]
    rows.extend({"key": key, "available": False} for key in (None, "", 3))
    assert failed_platform_keys({"platforms": rows}) == ("b", "a")
    assert failed_platform_keys({"platforms": (item,)}) == ()
    assert failed_platform_keys(None) == ()


def test_report_keeps_request_order_and_projects_platform_fields() -> None:
    report = PlatformSessionReport()
    report.record(_ok("mssp"))
    report.record(
        PlatformAttempt(
            key="mssw",
            name="mssw",
            authentication="session",
            available=False,
            code="PLATFORM_AUTH_REJECTED",
            detail={"http_status": 401, "message": "denied"},
            retryable=False,
        )
    )

    rows = report.payload()["platforms"]
    assert isinstance(rows, list)

    assert [item["key"] for item in rows] == ["mssp", "mssw"]
    assert rows[0]["available"] is True
    assert rows[0]["expiresAt"] == "2026-11-20T10:00:00+00:00"
    assert rows[1]["available"] is False
    assert rows[1]["error"] == {
        "code": "PLATFORM_AUTH_REJECTED",
        "detail": {"http_status": 401, "message": "denied"},
    }
    assert report.has_success is True
    assert report.has_failures is True
    assert [attempt.key for attempt in report.successes()] == ["mssp"]


def test_report_last_attempt_wins_and_can_project_a_subset() -> None:
    report = PlatformSessionReport()
    report.record(_ok("mssp"))
    report.record(_ok("mssw"))
    report.record(
        PlatformAttempt(
            key="mssp",
            name="mssp",
            authentication="session",
            available=False,
            code="PLATFORM_NETWORK_ERROR",
            retryable=True,
        )
    )

    rows = report.payload(["mssw", "mssp"])["platforms"]
    assert isinstance(rows, list)

    assert [item["key"] for item in rows] == ["mssw", "mssp"]
    assert rows[0]["available"] is True
    assert rows[1]["available"] is False
    assert rows[1]["error"]["retryable"] is True
    # last record wins; the first successful attempt is no longer reported
    assert [attempt.key for attempt in report.successes()] == ["mssw"]


def test_report_can_express_not_checked_without_fabricating_a_failure() -> None:
    report = PlatformSessionReport()
    report.record(
        PlatformAttempt(
            key="mssw",
            name="mssw",
            authentication="session",
            available=None,
            reason="budget_exhausted",
        )
    )

    rows = report.payload()["platforms"]
    assert isinstance(rows, list)

    assert rows[0] == {
        "key": "mssw",
        "name": "mssw",
        "authentication": "session",
        "available": None,
        "reason": "budget_exhausted",
    }
    assert report.has_failures is False
    assert report.has_success is False


def test_report_never_projects_session_material() -> None:
    report = PlatformSessionReport()
    report.record(
        PlatformAttempt(
            key="mssp",
            name="mssp",
            authentication="session",
            available=True,
            expires_at=datetime(2026, 11, 20, 10, 0, tzinfo=UTC),
            session={"cookie": "secret-cookie"},  # type: ignore[arg-type]
        )
    )

    rendered = json.dumps(report.payload(), ensure_ascii=False)

    assert "secret-cookie" not in rendered
    assert "cookie" not in rendered
