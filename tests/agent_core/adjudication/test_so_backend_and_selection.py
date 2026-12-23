"""so 后端契约 + 配置选择（单一装配：so/builtin/mcp 互斥，缺库不回落）。"""

from __future__ import annotations

import pytest
from muad_agent_core.adjudication.contracts import (
    AdjudicationRequest,
    AdjudicationVerdict,
)
from muad_agent_core.adjudication.settings import (
    AdjudicationMode,
    OnUnavailable,
)
from muad_agent_runtime.application.adjudication import (
    AdjudicationBackendKind,
    AdjudicationSettings,
    SoAdjudicationBackend,
    build_so_backend,
)


def _request() -> AdjudicationRequest:
    return AdjudicationRequest("c1", "bash /tmp/x.sh", "execute", "workspace", "EXTERNAL")


def test_from_env_default_is_mcp_and_audit_off() -> None:
    """未配任何档位键：通路默认 mcp，但全局 OFF（与未接入审核前的行为一致）。"""
    settings = AdjudicationSettings.from_env({})
    assert settings.backend is AdjudicationBackendKind.MCP
    assert settings.so_path == ""
    assert settings.mode is AdjudicationMode.OFF
    assert settings.on_unavailable is OnUnavailable.FAIL_CLOSED


def test_from_env_selects_so_and_matrix() -> None:
    settings = AdjudicationSettings.from_env(
        {
            "MUAD_ADJUDICATION_BACKEND": "so",
            "MUAD_ADJUDICATION_SO_PATH": "/app/lib/libx.so",
            "MUAD_ADJUDICATION_MODE": "OBSERVE",
            "MUAD_ADJUDICATION_ON_UNAVAILABLE": "FAIL_OPEN",
        }
    )
    assert settings.backend is AdjudicationBackendKind.SO
    assert settings.so_path == "/app/lib/libx.so"
    assert settings.mode is AdjudicationMode.OBSERVE
    assert settings.on_unavailable is OnUnavailable.FAIL_OPEN


def test_from_env_backcompat_verify_builtin() -> None:
    settings = AdjudicationSettings.from_env({"MUAD_ADJUDICATION_VERIFY_BUILTIN": "1"})
    assert settings.backend is AdjudicationBackendKind.BUILTIN


def test_explicit_backend_overrides_backcompat() -> None:
    settings = AdjudicationSettings.from_env(
        {"MUAD_ADJUDICATION_BACKEND": "mcp", "MUAD_ADJUDICATION_VERIFY_BUILTIN": "1"}
    )
    assert settings.backend is AdjudicationBackendKind.MCP


def test_parse_reads_backend_and_path() -> None:
    settings = AdjudicationSettings.parse(
        {"adjudication_backend": "so", "adjudication_so_path": "/x.so"}
    )
    assert settings.backend is AdjudicationBackendKind.SO
    assert settings.so_path == "/x.so"


@pytest.mark.asyncio
async def test_so_backend_missing_path_is_unavailable_not_fallback() -> None:
    backend = build_so_backend("")
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "unavailable"
    assert backend.adjudicator_ref == "so:<unset>@0"


@pytest.mark.asyncio
async def test_so_backend_parses_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = SoAdjudicationBackend("")
    backend._lib = object()  # type: ignore[assignment]  # 伪造"已加载"
    monkeypatch.setattr(
        backend, "_invoke", lambda _payload: b'{"decision":"review","reason":"risky"}'
    )
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "review"
    assert verdict.reason == "risky"


@pytest.mark.asyncio
async def test_so_backend_bad_decision_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = SoAdjudicationBackend("")
    backend._lib = object()  # type: ignore[assignment]
    monkeypatch.setattr(backend, "_invoke", lambda _payload: b'{"decision":"whatever"}')
    assert (await backend.adjudicate(_request())).decision == "unavailable"


@pytest.mark.asyncio
async def test_so_backend_bad_json_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = SoAdjudicationBackend("")
    backend._lib = object()  # type: ignore[assignment]
    monkeypatch.setattr(backend, "_invoke", lambda _payload: b"not-json")
    assert (await backend.adjudicate(_request())).decision == "unavailable"


@pytest.mark.asyncio
async def test_so_backend_load_error_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_path: str) -> object:
        raise OSError("no lib")

    monkeypatch.setattr("ctypes.CDLL", _boom)
    verdict = await build_so_backend("/no/such/lib.so").adjudicate(_request())
    assert verdict.decision == "unavailable"
    assert verdict.raw_ref.startswith("so:")
    assert verdict.source == "unavailable"


@pytest.mark.asyncio
async def test_so_backend_passes_through_source(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = SoAdjudicationBackend("")
    backend._lib = object()  # type: ignore[assignment]
    monkeypatch.setattr(
        backend,
        "_invoke",
        lambda _payload: b'{"decision":"allow","reason":"","source":"llm","score":9}',
    )
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "allow"
    assert verdict.source == "llm"  # 来源原样透传（审计用）
    assert "score" not in AdjudicationVerdict.__dataclass_fields__  # 附加信息仍不进契约


@pytest.mark.asyncio
async def test_builtin_backend_reports_source() -> None:
    from muad_agent_runtime.application.adjudication import BuiltinVerifyAdjudicationBackend

    verdict = await BuiltinVerifyAdjudicationBackend().adjudicate(_request())
    assert verdict.source == "builtin"


@pytest.mark.asyncio
async def test_so_backend_timeout_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from muad_agent_core.adjudication import so_backend as mod

    backend = SoAdjudicationBackend("")
    backend._lib = object()  # type: ignore[assignment]
    monkeypatch.setattr(backend, "_invoke", lambda _p: time.sleep(0.2))
    monkeypatch.setattr(mod, "_CALL_TIMEOUT_SECONDS", 0.01)
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "unavailable"
    assert verdict.reason == "so_timeout"


@pytest.mark.asyncio
async def test_so_backend_result_too_large_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_core.adjudication import so_backend as mod

    backend = SoAdjudicationBackend("")
    backend._lib = object()  # type: ignore[assignment]
    monkeypatch.setattr(backend, "_invoke", lambda _p: b"x" * (mod._MAX_RESULT_BYTES + 1))
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "unavailable"
    assert verdict.reason == "result_too_large"


@pytest.mark.asyncio
async def test_so_backend_command_too_long_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muad_agent_core.adjudication import so_backend as mod

    backend = SoAdjudicationBackend("")
    backend._lib = object()  # type: ignore[assignment]
    request = AdjudicationRequest(
        "c1", "x" * (mod._MAX_COMMAND_BYTES + 1), "execute", "workspace", "EXTERNAL"
    )
    verdict = await backend.adjudicate(request)
    assert verdict.decision == "unavailable"
    assert verdict.reason == "command_too_long"


@pytest.mark.asyncio
async def test_so_backend_missing_free_abi_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _adjudicate(_ptr: object) -> int:  # pragma: no cover - 仅作为符号存在
        return 0

    class _Lib:
        muad_adjudicate = staticmethod(_adjudicate)  # 只导出裁决、不导出 muad_free

    monkeypatch.setattr("ctypes.CDLL", lambda _path, *a, **k: _Lib())
    backend = build_so_backend("/x.so")
    verdict = await backend.adjudicate(_request())
    assert verdict.decision == "unavailable"
    assert verdict.reason == "so_abi_missing_free"
