"""准入 fail-closed：server 声明了 capability 但 tool 不在其 frozen catalog → 拒绝准入。

`_mcp_capability_error` 纯函数，配置驱动、不认具体 server/工具名。该模块导入
`schedule_admission`（含 Linux-only 的 sandbox），Windows 上整体 skip。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

pytest.importorskip("resource", reason="sandbox runner is Linux-only; admission wired via CI")

from muad_agent_worker.application.schedule_admission import (  # noqa: E402
    _mcp_capability_error,
    _snapshot_mcp,
)


@dataclass
class _Server:
    definitions: list[dict[str, Any]] = field(default_factory=list)
    capabilities: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Materials:
    mcp_servers: list[_Server] = field(default_factory=list)


def _cap(tool: str) -> dict[str, Any]:
    return {"role": "COMMAND_ADJUDICATOR", "tool": tool, "verdict_paths": {"decision": "d"}}


def test_no_capability_no_error() -> None:
    materials = _Materials(mcp_servers=[_Server(definitions=[{"name": "judge"}], capabilities=[])])
    assert _mcp_capability_error(materials) is None


def test_declared_tool_present_passes() -> None:
    materials = _Materials(
        mcp_servers=[_Server(definitions=[{"name": "judge"}], capabilities=[_cap("judge")])]
    )
    assert _mcp_capability_error(materials) is None


def test_declared_tool_missing_fails_closed() -> None:
    materials = _Materials(
        mcp_servers=[_Server(definitions=[{"name": "other"}], capabilities=[_cap("judge")])]
    )
    error = _mcp_capability_error(materials)
    assert error is not None
    assert error.code == "ADJUDICATOR_TOOL_MISSING"
    assert error.permanent is True


def test_snapshot_freezes_capabilities_no_secret() -> None:
    """能力声明随快照冻结；只冻结非密定义（无 secret）。"""

    @dataclass
    class _FullServer:
        mcp_server_id: Any = "00000000-0000-0000-0000-000000000001"
        key: str = "judge-srv"
        endpoint: str = "https://x"
        headers: dict[str, str] = field(default_factory=dict)
        secret_header: str | None = None
        catalog_revision: int = 3
        catalog_hash: str | None = "sha256:" + "a" * 64
        definitions: list[dict[str, Any]] = field(default_factory=lambda: [{"name": "judge"}])
        capabilities: list[dict[str, Any]] = field(default_factory=lambda: [_cap("judge")])

    materials = _Materials(mcp_servers=[_FullServer()])
    frozen = _snapshot_mcp(materials)
    assert len(frozen) == 1
    assert frozen[0].capabilities == [_cap("judge")]
    dumped = frozen[0].model_dump()
    assert "capabilities" in dumped
    # 能力声明不含任何密钥字段
    assert "secret" not in repr(dumped["capabilities"]).lower()


def test_first_bad_server_wins() -> None:
    materials = _Materials(
        mcp_servers=[
            _Server(definitions=[{"name": "judge"}], capabilities=[_cap("judge")]),
            _Server(definitions=[], capabilities=[_cap("missing")]),
        ]
    )
    error = _mcp_capability_error(materials)
    assert error is not None
    assert error.code == "ADJUDICATOR_TOOL_MISSING"
