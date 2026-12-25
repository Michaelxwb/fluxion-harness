"""审核挂起检查点：待确认命令的最终送审文本必须落库并在恢复后保留。"""

from __future__ import annotations

from muad_agent_core.agent.runner import _restore_reviews, _ReviewPending


def test_review_pending_payload_roundtrip_keeps_command_text() -> None:
    pending = _ReviewPending(
        command_id="call_1",
        final_command_text="sudo -n cat /etc/ssh/sshd_config",
        reason="执行已有脚本/内容不可见，需人工确认",
        prepared_args_hash="h",
        frozen_args={
            "target": "skill",
            "skill_key": "mss-host-exec",
            "argv": ["--host", "30.30.12.2", "--command", "sudo -n cat /etc/ssh/sshd_config"],
        },
        final_command_hash="abc",
        tool_name="execute",
    )

    restored = _restore_reviews((pending.as_payload(),))

    assert len(restored) == 1
    assert restored[0].command_id == "call_1"
    assert restored[0].final_command_text == "sudo -n cat /etc/ssh/sshd_config"
    assert restored[0].tool_name == "execute"


def test_restore_reviews_tolerates_legacy_payload_without_command_text() -> None:
    restored = _restore_reviews(({"tool_call_id": "c1", "reason": "risky"},))

    assert len(restored) == 1
    assert restored[0].final_command_text == ""
