"""审跑一致断言：final_command_hash != sha256(下发文本) 时 fail-closed（抛错）。"""

from __future__ import annotations

import pytest
from muad_agent_runtime.application.adjudication import (
    AuditConsistencyError,
    command_hash,
    verify_command_hash,
)


def test_matching_hash_passes() -> None:
    text = "rm -rf /data"
    verify_command_hash(command_hash(text), text)  # 不抛


def test_mismatched_text_fails_closed() -> None:
    expected = command_hash("rm -rf /data")
    with pytest.raises(AuditConsistencyError):
        verify_command_hash(expected, "rm -rf /other")


def test_tampered_hash_fails_closed() -> None:
    with pytest.raises(AuditConsistencyError):
        verify_command_hash("sha256:" + "0" * 64, "ls")


def test_hash_is_stable() -> None:
    assert command_hash("x") == command_hash("x")
    assert command_hash("x") != command_hash("X")
