"""快照冻结契约：SnapshotMcpServer 承载 capabilities，随快照定格、不含密钥、可模型往返。

纯契约测试（不依赖 Linux-only 的 schedule_admission），验证"能力映射随快照冻结"的数据形状。
"""

from __future__ import annotations

from muad_contracts import SnapshotMcpServer

CAP = {
    "role": "COMMAND_ADJUDICATOR",
    "tool": "judge",
    "request_map": {"cmd": "command"},
    "verdict_paths": {"decision": "data.decision", "reason": "data.reason"},
}


_UUID = "00000000-0000-0000-0000-000000000001"
_HASH = "sha256:" + "a" * 64


def _server(**over: object) -> SnapshotMcpServer:
    payload = {
        "server_id": _UUID,
        "key": "judge-srv",
        "endpoint": "https://x",
        "headers": {},
        "secret_header": None,
        "catalog_revision": 3,
        "catalog_hash": _HASH,
        "definitions": [{"name": "judge"}],
        "capabilities": [CAP],
    }
    payload.update(over)
    return SnapshotMcpServer.model_validate(payload)


def test_snapshot_carries_capabilities() -> None:
    server = _server()
    assert server.capabilities == [CAP]


def test_snapshot_defaults_to_empty_capabilities() -> None:
    payload = {
        "server_id": _UUID,
        "key": "k",
        "endpoint": "https://x",
        "headers": {},
    }
    server = SnapshotMcpServer.model_validate(payload)
    assert server.capabilities == []


def test_snapshot_capabilities_roundtrip() -> None:
    server = _server()
    restored = SnapshotMcpServer.model_validate(server.model_dump())
    assert restored.capabilities == [CAP]


def test_snapshot_capabilities_carry_no_secret() -> None:
    server = _server()
    dumped = server.model_dump()
    assert "secret" not in repr(dumped["capabilities"]).lower()
    # secret_header 只记录头名，不含凭据值
    assert "auth_secret" not in dumped
