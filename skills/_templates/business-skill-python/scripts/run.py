#!/usr/bin/env python3
"""Business-skill template: argv contract -> session-manager state -> requests call.

Copy this file into a Skill package's ``scripts/`` directory and edit the three
constants.  It uses only the standard library plus ``requests``.

- The default executable entry uses ``argv`` long options declared in SKILL.md's
  ``invocation_contract``: ``--company-id`` (required digits) and the bare
  existence flag ``--no-wecom-push``. Keep argparse options and the contract in sync.
- ``session-manager`` is injected by the platform and returns the current
  execution's session state file. For local debugging without a runtime set
  ``MUAD_LOCAL_SESSION_STATE`` to a state file with the same shape.
- Failures exit non-zero with the last stderr line a JSON envelope
  ``{"ok":false,"error":{"code":...,"message":...,"retryable":...}}``.
  Success writes deliverables first and prints one bounded JSON summary to stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import requests

# --- edit these three values -------------------------------------------------
PLATFORM = "example_platform"
SKILL_NAME = "business-skill-python-template"
EXAMPLE_PATH = "/api/v1/example"
# -----------------------------------------------------------------------------
#: The complete result is always written to SKILL_OUTPUT_DIR/result.json when the
#: output directory is provided; stdout stays bounded (large results become a summary).
MAX_STDOUT_RESULT_BYTES = 8 * 1024


class SkillError(Exception):
    """Real failure with a stable code/message/retryable envelope."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # Never echo raw CLI values (they can contain secrets or log noise).
        raise SkillError(
            "INVALID_ARGUMENTS",
            "命令行参数不合法：请使用长选项 --company-id <纯数字>；布尔开关只写裸 --no-wecom-push",
            retryable=True,
        )


def _company_id(value: str) -> str:
    if not re.fullmatch(r"[0-9]+", value):
        raise argparse.ArgumentTypeError("company-id must be ASCII digits")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = _ArgumentParser(description="Business-skill template", allow_abbrev=False)
    parser.add_argument("--company-id", required=True, type=_company_id, help="客户 ID（纯数字）")
    parser.add_argument(
        "--no-wecom-push",
        action="store_true",
        help="布尔开关：出现为 true，省略为 false（不要写 --no-wecom-push=true）",
    )
    return parser.parse_args(argv)


def _failed_platforms(stderr: str) -> list[str]:
    """Read the CLI's platform_sessions report; never guess a platform name."""
    for line in reversed(stderr.splitlines()):
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        report = payload.get("platform_sessions")
        platforms = report.get("platforms") if isinstance(report, dict) else None
        if not isinstance(platforms, list):
            continue
        return [
            str(item.get("key"))
            for item in platforms
            if isinstance(item, dict) and item.get("available") is False and item.get("key")
        ]
    return []


def resolve_state_file() -> str:
    local = os.environ.get("MUAD_LOCAL_SESSION_STATE", "").strip()
    if not os.environ.get("MUAD_SESSION_SOCKET") and local and Path(local).is_file():
        return local
    try:
        completed = subprocess.run(
            ["session-manager", "get-state", "--skill-name", SKILL_NAME],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SkillError(
            "PLATFORM_AUTH_REJECTED",
            f"session-manager 无法运行: {type(error).__name__}",
        ) from error
    if completed.returncode != 0:
        failed = _failed_platforms(completed.stderr or "")
        if failed:
            raise SkillError(
                "PLATFORM_AUTH_REJECTED",
                "平台登录态获取失败：" + ", ".join(failed) + "；请在 Console 检查对应平台凭据后重试",
            )
        raise SkillError(
            "PLATFORM_AUTH_REJECTED",
            f"session-manager get-state failed (exit {completed.returncode})",
        )
    try:
        return str(json.loads(completed.stdout)["sessionStateFile"])
    except (ValueError, KeyError, TypeError) as error:
        raise SkillError("PLATFORM_AUTH_REJECTED", "session-manager output is invalid") from error


def load_platform_state(state_file: str) -> tuple[str, dict[str, str]]:
    try:
        state = json.loads(Path(state_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SkillError("PLATFORM_AUTH_REJECTED", "session state is unreadable") from error
    section = (state.get("platforms") or {}).get(PLATFORM)
    if not isinstance(section, dict):
        raise SkillError("PLATFORM_AUTH_REJECTED", f"session state has no platform {PLATFORM}")
    profile = section.get("requestProfile") or {}
    base_url = str(profile.get("baseUrl") or "").rstrip("/")
    if not base_url:
        raise SkillError("PLATFORM_AUTH_REJECTED", f"platform {PLATFORM} has no baseUrl in session state")

    cookies = section.get("cookies") or []
    cookie_pairs = [
        f"{item.get('name')}={item.get('value')}"
        for item in cookies
        if isinstance(item, dict) and item.get("name") and item.get("value") is not None
    ]
    headers: dict[str, str] = {}
    if cookie_pairs:
        headers["Cookie"] = "; ".join(cookie_pairs)
    for key, value in (profile.get("hostHeader") or {}).items():
        headers[str(key)] = str(value)
    if profile.get("referer"):
        headers["Referer"] = str(profile["referer"])
    for mapping in profile.get("csrf") or []:
        if not isinstance(mapping, dict):
            continue
        cookie_name, header_name = mapping.get("cookie"), mapping.get("header")
        if not cookie_name or not header_name:
            continue
        value = next(
            (
                item.get("value")
                for item in cookies
                if isinstance(item, dict) and item.get("name") == cookie_name
            ),
            None,
        )
        if value:
            headers[str(header_name)] = str(value)
    for key, value in (profile.get("staticHeaders") or {}).items():
        headers[str(key)] = str(value)
    return base_url, headers


def _write_result(out_dir: str, serialized: str) -> bool:
    if not out_dir:
        return False
    try:
        target = Path(out_dir)
        target.mkdir(parents=True, exist_ok=True)
        (target / "result.json").write_text(serialized, encoding="utf-8")
    except OSError as error:
        raise SkillError("SKILL_EXECUTION_FAILED", "交付物保存失败，结果未交付") from error
    return True


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    base_url, headers = load_platform_state(resolve_state_file())
    response = requests.get(
        base_url + EXAMPLE_PATH,
        params={"companyId": args.company_id},
        headers=headers,
        timeout=30,
    )
    if response.status_code >= 400:
        raise SkillError("PLATFORM_BUSINESS_ERROR", f"{PLATFORM} returned HTTP {response.status_code}")

    result: dict[str, Any] = {
        "ok": True,
        "companyId": args.company_id,
        "wecomPush": not args.no_wecom_push,
        "status": response.status_code,
    }
    serialized = json.dumps(result, ensure_ascii=False)
    out_dir = os.environ.get("SKILL_OUTPUT_DIR", "").strip()
    # Deliverables are persisted before a success summary can be printed: a failed
    # mandatory write raises and never claims the result was delivered.
    written = _write_result(out_dir, serialized)
    if len(serialized.encode("utf-8")) > MAX_STDOUT_RESULT_BYTES:
        if not written:
            raise SkillError(
                "SKILL_EXECUTION_FAILED",
                "结果超过内联上限且没有可写的 SKILL_OUTPUT_DIR，结果未交付",
            )
        result = {
            "ok": True,
            "truncated": True,
            "summary": "结果较大，完整内容见附件 result.json",
            "fields": sorted(result),
            "artifact": "result.json",
        }
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _emit_error(code: str, message: str, retryable: bool) -> None:
    safe_message = (message or "处理失败，请稍后重试")[:500]
    print(
        json.dumps(
            {
                "ok": False,
                "error": {
                    "code": code or "SKILL_EXECUTION_FAILED",
                    "message": safe_message,
                    "retryable": bool(retryable),
                },
            },
            ensure_ascii=False,
        ),
        file=sys.stderr,
    )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SkillError as error:
        _emit_error(error.code, error.message, error.retryable)
        sys.exit(1)
    except Exception as error:  # noqa: BLE001 - fail loud: safe envelope + non-zero exit
        _emit_error("SKILL_EXECUTION_FAILED", str(error) or "处理失败，请稍后重试", False)
        sys.exit(1)
