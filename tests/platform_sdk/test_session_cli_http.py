"""`session-manager http`：从 stdin 读一帧业务请求，交给平台桥代发。

技能侧不再 import 平台 SDK，HTTP 全部经这个子命令走执行期桥。
"""

from __future__ import annotations

import io
import json
import sys
from typing import Any

import pytest
from muad_platform_sdk import session_cli

pytestmark = pytest.mark.unit


def _run(monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    monkeypatch.setattr(sys, "argv", ["session-cli", "http"])


def test_http_forwards_frame_and_prints_response(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, Any] = {}

    def fake_exchange(request: dict[str, Any]) -> dict[str, Any]:
        captured.update(request)
        return {"status": 200, "headers": {}, "body": "{}", "truncated": False}

    monkeypatch.setattr(session_cli, "_exchange", fake_exchange)
    _run(
        monkeypatch,
        {"platform": "mss-server", "method": "GET", "path": "/api/admin/state", "query": {"a": 1}},
    )

    assert session_cli.main() == 0
    assert captured == {
        "http": True,
        "platform": "mss-server",
        "method": "GET",
        "path": "/api/admin/state",
        "query": {"a": 1},
    }
    assert json.loads(capsys.readouterr().out)["status"] == 200


def test_http_reports_bridge_error_on_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        session_cli,
        "_exchange",
        lambda request: {"error": "CREDENTIAL_MISSING", "detail": {"platform": "mss-server"}},
    )
    _run(monkeypatch, {"platform": "mss-server", "method": "POST", "path": "/api/v1/ai/exec"})

    assert session_cli.main() == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert error["code"] == "CREDENTIAL_MISSING"
    assert error["detail"]["platform"] == "mss-server"


def test_http_rejects_unknown_fields(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    called: list[dict[str, Any]] = []
    monkeypatch.setattr(session_cli, "_exchange", lambda request: called.append(request) or {})
    _run(monkeypatch, {"platform": "mss-server", "method": "GET", "path": "/x", "credential": "secret"})

    assert session_cli.main() == 2
    assert called == []
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "invalid_arguments"


def test_http_rejects_non_object_body(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(session_cli, "_exchange", lambda request: {"status": 200})
    _run(monkeypatch, {"platform": "mss-server", "method": "POST", "path": "/x", "body": "raw"})

    assert session_cli.main() == 2
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "invalid_arguments"


def test_http_requires_missing_platform(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(session_cli, "_exchange", lambda request: {"status": 200})
    _run(monkeypatch, {"method": "GET", "path": "/x"})

    assert session_cli.main() == 2
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "invalid_arguments"


def test_http_reports_unavailable_bridge(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(session_cli, "_exchange", lambda request: None)
    _run(monkeypatch, {"platform": "mss-server", "method": "GET", "path": "/x"})

    assert session_cli.main() == 2
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "session_unavailable"
