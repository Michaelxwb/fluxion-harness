"""S-13 / S-15 / S-19 本地 Docker 补充验证。

真实边界：Linux `linux/amd64` 容器、真实 bwrap、真实 tmpfs 与真实 UID 线程计数。
不在 macOS 宿主上回退执行；Docker 不可用时直接失败，不 skip。
"""

from __future__ import annotations

from typing import Any, cast

from tests.acceptance.user_skill_sandbox.sandboxed_support import run_probe


def test_s13_16mib_tmpfs_rejects_17mib_write() -> None:
    payload = run_probe("tmpfs_limit")
    assert payload["ok"] is True, payload
    result = cast(dict[str, Any], payload["result"])
    assert result["status"] == "FAILED", result
    assert "No space left" in result["stderr"], result


def test_s15_thread_baseline_4096_succeeds_and_1024_is_not_started() -> None:
    payload = run_probe("thread_baseline")
    assert payload["ok"] is True, payload

    ok = cast(dict[str, Any], payload["limit_4096"])
    old = cast(dict[str, Any], payload["limit_1024"])
    assert ok["status"] == "SUCCEEDED", ok
    assert old["status"] == "FAILED", old
    assert old["execution_started"] is False, old
    assert old["output_notice"] == "SANDBOX_START_FAILED", old
    assert "bwrap:" in old["stderr"], old
