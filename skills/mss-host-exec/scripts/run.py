#!/usr/bin/env python3
"""mss-host-exec：经 mss-server 通道列机器 / 下发单条命令并取回结果。

本技能只描述通道：地址与凭据全部由调用方在参数里给出（对话中按次提供，
或取自用户记忆），不读环境变量、不读配置文件、不写任何文件。
本脚本只做 HTTP 调用，不执行任何本地命令。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT_MS = 10_000
DEFAULT_MAX_OUTPUT_KB = 32
DEFAULT_POLL_INTERVAL_MS = 500
PAYLOAD_CAP_BYTES = 56 * 1024
LIST_SENTINEL_COMMAND = "list-terminals"
UPLOAD_SENTINEL_COMMAND = "upload-file"
DOWNLOAD_SENTINEL_COMMAND = "download-file"
DEFAULT_CHUNK_KB = 3
DEFAULT_DOWNLOAD_CHUNK_KB = 12
MAX_TRANSFER_BYTES = 8 * 1024 * 1024
MAX_UPLOAD_BYTES = MAX_TRANSFER_BYTES
MULTI_COMMAND_TOKENS = ("\n", "\r", ";", "&&", "||", "`", "$(")
_SECRETS: list[str] = []


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mss-host-exec",
        description="mss-server 通道：列机器（list）或下发单条命令（exec）",
    )
    parser.add_argument("--action", choices=("exec", "list", "upload", "download"), default="exec")
    parser.add_argument("--base", default="", help="mss-server 地址，例如 http://10.0.0.5:9002")
    parser.add_argument("--host", default="", help="目标主机 IP 或终端标识（exec 必填）")
    parser.add_argument("--command", required=True, help="单条命令原文；list 时固定写 list-terminals")
    parser.add_argument("--ticket", default="", help="会话 ticket（mssb_...），一次性、绑定单机")
    parser.add_argument("--user", default="", help="终端/AI 用户名")
    parser.add_argument("--password", default="", help="终端/AI 口令")
    # 同时接受连字符与下划线写法：契约 schema 用 admin_user/…，命令行惯用 admin-user/…。
    parser.add_argument("--admin-user", "--admin_user", dest="admin_user", default="", help="管理台用户名（list 用）")
    parser.add_argument("--admin-password", "--admin_password", dest="admin_password", default="", help="管理台口令（list 用）")
    parser.add_argument("--admin-token", "--admin_token", dest="admin_token", default="", help="管理台 X-Mss-Admin-Token（list 用）")
    parser.add_argument("--timeout-ms", "--timeout_ms", dest="timeout_ms", default=str(DEFAULT_TIMEOUT_MS))
    parser.add_argument("--max-output-kb", "--max_output_kb", dest="max_output_kb", default=str(DEFAULT_MAX_OUTPUT_KB))
    parser.add_argument("--file", default="", help="upload 用：本地文件路径（沙箱内可见）；download 用：本地落盘路径")
    parser.add_argument(
        "--remote-path", "--remote_path", dest="remote_path", default="", help="upload 用：目标绝对路径（POSIX shell 终端）"
    )
    parser.add_argument("--chunk-kb", "--chunk_kb", dest="chunk_kb", default="", help="分块大小（KB）；upload 默认 3，download 默认 12")
    parser.add_argument("--dry-run", "--dry_run", dest="dry_run", action="store_true", help="只打印计划命令，不发请求")
    return parser


def _remember_secret(value: str) -> str:
    # 过短的值（<4）脱敏会误伤正常文本（例如 ticket 恰好是 "t"），不做替换。
    if len(value) >= 4 and value not in _SECRETS:
        _SECRETS.append(value)
    return value


def _redact(text: str) -> str:
    for secret in _SECRETS:
        text = text.replace(secret, "***")
    return text


def _redact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: _redact(value) if isinstance(value, str) else value
        for key, value in payload.items()
    }


def _reject_multi_command(command: str) -> str | None:
    for token in MULTI_COMMAND_TOKENS:
        if token in command:
            shown = token.replace("\n", "\\n").replace("\r", "\\r")
            return (
                f"拒绝执行：命令包含多命令/命令替换符号 {shown!r}。"
                "一次只下发一条命令，请拆成多次调用。"
            )
    return None


def _request(
    base: str,
    path: str,
    *,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
    timeout_sec: float,
) -> dict[str, Any]:
    url = base.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(request, timeout=timeout_sec) as response:
        raw = response.read().decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"ok": False, "status": "malformed_response", "error": raw[:500]}
    return parsed if isinstance(parsed, dict) else {"ok": False, "status": "malformed_response"}


def _execute(
    base: str,
    headers: dict[str, str],
    command: str,
    timeout_ms: int,
    max_output_kb: int,
) -> dict[str, Any]:
    timeout_sec = max(timeout_ms / 1000.0, 1.0) + 10.0
    submitted = _request(
        base,
        "/api/v1/ai/exec",
        headers=headers,
        body={
            "type": "exec",
            "payload": {
                "command": command,
                "timeoutMs": timeout_ms,
                "maxOutputKB": max_output_kb,
            },
        },
        timeout_sec=timeout_sec,
    )
    if submitted.get("ok") is False:
        return submitted

    submitted_data = submitted.get("data")
    data: dict[str, Any] = submitted_data if isinstance(submitted_data, dict) else {}
    # 受理响应形如 {"code":0,"data":{"cmdId":"cmd-xxx",...}}；兼容旧字段名。
    cmd_id = data.get("cmdId") or data.get("executionId") or data.get("id") or data.get("taskId")
    if not cmd_id:
        return {"ok": False, "status": "malformed_response", "error": "下发响应缺少 cmdId"}

    deadline = time.monotonic() + timeout_sec
    last_state = ""
    while time.monotonic() < deadline:
        fetched = _request(
            base,
            f"/api/v1/ai/result?cmdId={cmd_id}",
            headers=headers,
            timeout_sec=timeout_sec,
        )
        if fetched.get("ok") is False:
            return fetched
        fetched_data = fetched.get("data")
        payload: dict[str, Any] = fetched_data if isinstance(fetched_data, dict) else fetched
        # 结果响应形如 {"code":0,"data":{"state":"done","result":{...}}}；真实内容在 result 里。
        state = str(payload.get("state") or payload.get("status") or "").lower()
        last_state = state
        if state in (
            "done",
            "finished",
            "success",
            "completed",
            "failed",
            "error",
            "timeout",
            "rejected",
        ):
            raw_result = payload.get("result")
            result: dict[str, Any] = raw_result if isinstance(raw_result, dict) else payload
            result_status = str(result.get("status") or "").lower()
            if result_status:
                ok = result_status in ("ok", "success", "completed", "done", "finished")
            else:
                ok = state in ("done", "finished", "success", "completed")
            return {
                "ok": ok,
                "status": result_status or state or "ok",
                "cmd_id": cmd_id,
                "exit_code": result.get("exitCode", result.get("exit_code")),
                "stdout": result.get("stdout", result.get("output", "")),
                "stderr": result.get("stderr", ""),
                "truncated": bool(result.get("truncated", False)),
                "error": result.get("error"),
            }
        time.sleep(DEFAULT_POLL_INTERVAL_MS / 1000.0)
    return {
        "ok": False,
        "status": "timeout",
        "error": f"等待远端结果超时（最后状态 {last_state or 'unknown'}）",
        "cmd_id": cmd_id,
    }


def _list_terminals(base: str, headers: dict[str, str], timeout_sec: float) -> dict[str, Any]:
    fetched = _request(base, "/api/admin/state", headers=headers, timeout_sec=timeout_sec)
    if fetched.get("ok") is False:
        return fetched
    fetched_data = fetched.get("data")
    data: dict[str, Any] = fetched_data if isinstance(fetched_data, dict) else fetched
    terminals_raw = data.get("terminals")
    terminals: list[dict[str, Any]] = []
    if isinstance(terminals_raw, list):
        terminals = [item for item in terminals_raw if isinstance(item, dict)]
    rows: list[dict[str, Any]] = []
    for item in terminals:
        rows.append(
            {
                "terminalId": item.get("terminalId"),
                "hostname": item.get("hostname"),
                "ip": item.get("ip"),
                "platform": item.get("platform"),
                "online": item.get("online"),
            }
        )
    return {"ok": True, "status": "ok", "count": len(rows), "terminals": rows}


def _fit_payload(payload: dict[str, Any]) -> str:
    serialized = json.dumps(payload, ensure_ascii=False)
    if len(serialized.encode("utf-8")) <= PAYLOAD_CAP_BYTES:
        return serialized
    capped = dict(payload)
    for field in ("stdout", "stderr"):
        text = capped.get(field)
        if not isinstance(text, str) or not text:
            continue
        raw = text.encode("utf-8")
        if len(raw) <= PAYLOAD_CAP_BYTES // 2:
            continue
        capped[field] = raw[: PAYLOAD_CAP_BYTES // 2].decode("utf-8", errors="ignore")
        capped["truncated"] = True
        capped["truncated_reason"] = "sandbox_output_limit"
    return json.dumps(capped, ensure_ascii=False)


def _emit(payload: dict[str, Any]) -> int:
    print(_fit_payload(_redact_payload(payload)))
    return 0


def _missing(names: list[tuple[str, str]]) -> list[str]:
    return [name for name, value in names if not value]


def _run_list(args: argparse.Namespace) -> int:
    if args.command.strip() != LIST_SENTINEL_COMMAND:
        return _emit(
            {
                "ok": False,
                "status": "rejected",
                "command": args.command,
                "error": f"action=list 时必须写 --command {LIST_SENTINEL_COMMAND} 作为审核占位",
            }
        )
    base = args.base
    admin_user = _remember_secret(args.admin_user)
    admin_password = _remember_secret(args.admin_password)
    admin_token = _remember_secret(args.admin_token)
    missing = _missing([("base", base), ("admin_user", admin_user), ("admin_password", admin_password)])
    if missing:
        return _emit(
            {
                "ok": False,
                "status": "config_error",
                "command": args.command,
                "error": "请在对话中提供 mss 地址与管理台凭据，缺少：" + ", ".join(missing),
            }
        )
    basic = "Basic " + base64.b64encode(f"{admin_user}:{admin_password}".encode("utf-8")).decode("ascii")
    headers = {"Authorization": basic, "Content-Type": "application/json"}
    if admin_token:
        headers["X-Mss-Admin-Token"] = admin_token
    try:
        result = _list_terminals(base, headers, max(int(args.timeout_ms), 1) / 1000.0 + 10.0)
    except urllib.error.HTTPError as exc:
        result = {"ok": False, "status": "http_%s" % exc.code, "error": exc.read().decode("utf-8", "replace")[:500]}
        if exc.code == 401:
            result["hint"] = (
                "Basic 认证失败：exec 用 --user/--password（终端/AI 口令），"
                "list 用 --admin-user/--admin-password（管理台口令），两套凭据不要混用。"
            )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        result = {"ok": False, "status": "network_error", "error": str(exc)}
    result["command"] = args.command
    return _emit(result)


def _run_exec(args: argparse.Namespace) -> int:
    if not args.host:
        return _emit({"ok": False, "status": "config_error", "error": "action=exec 需要 --host"})
    reason = _reject_multi_command(args.command)
    if reason:
        return _emit(
            {
                "ok": False,
                "status": "rejected",
                "host": args.host,
                "command": args.command,
                "error": reason,
            }
        )

    base = args.base
    user = _remember_secret(args.user)
    password = _remember_secret(args.password)
    ticket = _remember_secret(args.ticket)
    missing = _missing([("base", base), ("user", user), ("password", password), ("ticket", ticket)])
    if missing:
        return _emit(
            {
                "ok": False,
                "status": "config_error",
                "host": args.host,
                "command": args.command,
                "error": "请在对话中提供 mss 地址、账号、口令与 ticket，缺少：" + ", ".join(missing),
            }
        )

    basic = "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    headers = {
        "Authorization": basic,
        "Content-Type": "application/json",
        "X-Mss-Session-Ticket": ticket,
    }
    try:
        result = _execute(
            base,
            headers,
            args.command,
            max(int(args.timeout_ms), 1),
            max(int(args.max_output_kb), 1),
        )
    except urllib.error.HTTPError as exc:
        result = {"ok": False, "status": "http_%s" % exc.code, "error": exc.read().decode("utf-8", "replace")[:500]}
        if exc.code == 401:
            result["hint"] = (
                "Basic 认证失败：exec 用 --user/--password（终端/AI 口令），"
                "list 用 --admin-user/--admin-password（管理台口令），两套凭据不要混用。"
            )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        result = {"ok": False, "status": "network_error", "error": str(exc)}
    result.update({"host": args.host, "command": args.command})
    return _emit(result)


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _upload_commands(data: bytes, remote_path: str, chunk_kb: int) -> list[str]:
    """把文件切成 base64 分块，逐块 append 到远端；首块覆盖，其余追加。"""
    chunk_size = max(chunk_kb, 1) * 1024
    quoted_path = _shell_quote(remote_path)
    commands: list[str] = []
    for offset in range(0, len(data), chunk_size):
        chunk = data[offset : offset + chunk_size]
        b64 = base64.b64encode(chunk).decode("ascii")
        redirect = ">" if offset == 0 else ">>"
        commands.append(f"printf '%s' '{b64}' | base64 -d {redirect} {quoted_path}")
    return commands


def _run_upload(args: argparse.Namespace) -> int:
    if args.command.strip() != UPLOAD_SENTINEL_COMMAND:
        return _emit(
            {
                "ok": False,
                "status": "rejected",
                "command": args.command,
                "error": f"action=upload 时必须写 --command {UPLOAD_SENTINEL_COMMAND} 作为审核占位",
            }
        )
    remote_path = args.remote_path.strip()
    problems: list[str] = []
    if not args.host:
        problems.append("缺少 --host")
    if not args.file:
        problems.append("缺少 --file")
    if not remote_path.startswith("/"):
        problems.append("--remote-path 必须是 POSIX 绝对路径（以 / 开头）")
    chunk_kb = int(args.chunk_kb or DEFAULT_CHUNK_KB)
    if chunk_kb < 1 or chunk_kb > 32:
        problems.append("--chunk-kb 取值 1..32")
    local = Path(args.file) if args.file else None
    if local is not None and args.file:
        if not local.is_file():
            problems.append(f"本地文件不存在：{args.file}")
        elif local.stat().st_size == 0:
            problems.append("本地文件为空")
        elif local.stat().st_size > MAX_UPLOAD_BYTES:
            problems.append(f"文件超过上限 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB，请分片后分批上传")
    if problems:
        return _emit({"ok": False, "status": "config_error", "error": "；".join(problems)})

    assert local is not None
    data = local.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    commands = _upload_commands(data, remote_path, chunk_kb)
    if args.dry_run:
        chunk_size = chunk_kb * 1024
        quoted_path = _shell_quote(remote_path)
        preview = [
            f"printf '%s' '<base64 {len(base64.b64encode(data[offset:offset + chunk_size]))} chars>' "
            f"| base64 -d {'>' if offset == 0 else '>>'} {quoted_path}"
            for offset in range(0, len(data), chunk_size)
        ]
        return _emit(
            {
                "ok": True,
                "status": "dry_run",
                "host": args.host,
                "remote_path": remote_path,
                "bytes": len(data),
                "sha256": digest,
                "chunk_kb": chunk_kb,
                "chunks": len(commands),
                "commands": preview,
            }
        )

    user = _remember_secret(args.user)
    password = _remember_secret(args.password)
    ticket = _remember_secret(args.ticket)
    missing = _missing([("base", args.base), ("user", user), ("password", password), ("ticket", ticket)])
    if missing:
        return _emit(
            {
                "ok": False,
                "status": "config_error",
                "host": args.host,
                "error": "请在对话中提供 mss 地址、账号、口令与 ticket，缺少：" + ", ".join(missing),
            }
        )
    basic = "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    headers = {"Authorization": basic, "Content-Type": "application/json", "X-Mss-Session-Ticket": ticket}
    timeout_ms = max(int(args.timeout_ms), 1)
    max_output_kb = max(int(args.max_output_kb), 1)

    for index, command in enumerate(commands, start=1):
        result = _execute(args.base, headers, command, timeout_ms, max_output_kb)
        if not result.get("ok"):
            cleanup = _execute(args.base, headers, f"rm -f {_shell_quote(remote_path)}", timeout_ms, max_output_kb)
            return _emit(
                {
                    "ok": False,
                    "status": "upload_failed",
                    "host": args.host,
                    "remote_path": remote_path,
                    "bytes": len(data),
                    "sha256": digest,
                    "failed_chunk": index,
                    "chunks": len(commands),
                    "remote_error": result.get("stderr") or result.get("error"),
                    "cleaned": bool(cleanup.get("ok")),
                }
            )

    verified: Any = "unavailable"
    check = _execute(args.base, headers, f"sha256sum {_shell_quote(remote_path)}", timeout_ms, max_output_kb)
    if check.get("ok"):
        remote_digest = (check.get("stdout") or "").split(" ")[0].strip()
        verified = remote_digest == digest
    return _emit(
        {
            "ok": verified is not False,
            "status": "verified" if verified is True else "uploaded",
            "host": args.host,
            "remote_path": remote_path,
            "bytes": len(data),
            "sha256": digest,
            "chunk_kb": chunk_kb,
            "chunks": len(commands),
            "verified": verified,
        }
    )


def _download_commands(remote_path: str, chunk_bytes: int, chunks: int) -> list[str]:
    """逐块 dd 读取远端文件并 base64 单行输出，供本地解码拼接。"""
    quoted_path = _shell_quote(remote_path)
    return [
        f"dd if={quoted_path} bs={chunk_bytes} skip={index} count=1 2>/dev/null | base64 | tr -d '\\n'"
        for index in range(chunks)
    ]


def _run_download(args: argparse.Namespace) -> int:
    if args.command.strip() != DOWNLOAD_SENTINEL_COMMAND:
        return _emit(
            {
                "ok": False,
                "status": "rejected",
                "command": args.command,
                "error": f"action=download 时必须写 --command {DOWNLOAD_SENTINEL_COMMAND} 作为审核占位",
            }
        )
    remote_path = args.remote_path.strip()
    problems: list[str] = []
    if not args.host:
        problems.append("缺少 --host")
    if not args.file:
        problems.append("缺少 --file（本地落盘路径）")
    if not remote_path.startswith("/"):
        problems.append("--remote-path 必须是 POSIX 绝对路径（以 / 开头）")
    chunk_kb = int(args.chunk_kb or DEFAULT_DOWNLOAD_CHUNK_KB)
    if chunk_kb < 1 or chunk_kb > 32:
        problems.append("--chunk-kb 取值 1..32")
    if problems:
        return _emit({"ok": False, "status": "config_error", "error": "；".join(problems)})

    user = _remember_secret(args.user)
    password = _remember_secret(args.password)
    ticket = _remember_secret(args.ticket)
    missing = _missing([("base", args.base), ("user", user), ("password", password), ("ticket", ticket)])
    if missing:
        return _emit(
            {
                "ok": False,
                "status": "config_error",
                "host": args.host,
                "error": "请在对话中提供 mss 地址、账号、口令与 ticket，缺少：" + ", ".join(missing),
            }
        )
    basic = "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    headers = {"Authorization": basic, "Content-Type": "application/json", "X-Mss-Session-Ticket": ticket}
    timeout_ms = max(int(args.timeout_ms), 1)
    max_output_kb = max(int(args.max_output_kb), 1)
    quoted_path = _shell_quote(remote_path)

    size_result = _execute(args.base, headers, f"wc -c < {quoted_path}", timeout_ms, max_output_kb)
    if not size_result.get("ok"):
        return _emit(
            {
                "ok": False,
                "status": "remote_error",
                "host": args.host,
                "remote_path": remote_path,
                "remote_error": size_result.get("stderr") or size_result.get("error"),
            }
        )
    try:
        total = int((size_result.get("stdout") or "").strip().split()[0])
    except (IndexError, ValueError):
        return _emit(
            {
                "ok": False,
                "status": "remote_error",
                "host": args.host,
                "remote_path": remote_path,
                "error": "无法解析远端文件大小（wc -c 输出异常）",
            }
        )
    if total > MAX_TRANSFER_BYTES:
        return _emit(
            {
                "ok": False,
                "status": "too_large",
                "host": args.host,
                "remote_path": remote_path,
                "bytes": total,
                "error": f"文件超过 {MAX_TRANSFER_BYTES // (1024 * 1024)}MB，请先分片或改用终端侧命令处理",
            }
        )

    chunk_bytes = chunk_kb * 1024
    chunks = (total + chunk_bytes - 1) // chunk_bytes
    commands = _download_commands(remote_path, chunk_bytes, chunks)
    if args.dry_run:
        return _emit(
            {
                "ok": True,
                "status": "dry_run",
                "host": args.host,
                "remote_path": remote_path,
                "bytes": total,
                "chunk_kb": chunk_kb,
                "chunks": chunks,
                "commands": commands,
            }
        )

    collected = bytearray()
    for index, command in enumerate(commands, start=1):
        result = _execute(args.base, headers, command, timeout_ms, max_output_kb)
        if not result.get("ok"):
            return _emit(
                {
                    "ok": False,
                    "status": "download_failed",
                    "host": args.host,
                    "remote_path": remote_path,
                    "failed_chunk": index,
                    "chunks": chunks,
                    "remote_error": result.get("stderr") or result.get("error"),
                }
            )
        try:
            collected.extend(base64.b64decode((result.get("stdout") or "").strip()))
        except (ValueError, TypeError):
            return _emit(
                {
                    "ok": False,
                    "status": "decode_failed",
                    "host": args.host,
                    "remote_path": remote_path,
                    "failed_chunk": index,
                }
            )

    data = bytes(collected)
    digest = hashlib.sha256(data).hexdigest()
    verified: Any = "unavailable"
    check = _execute(args.base, headers, f"sha256sum {quoted_path}", timeout_ms, max_output_kb)
    if check.get("ok"):
        verified = (check.get("stdout") or "").split(" ")[0].strip() == digest
    if verified is False or len(data) != total:
        return _emit(
            {
                "ok": False,
                "status": "verify_failed",
                "host": args.host,
                "remote_path": remote_path,
                "bytes": len(data),
                "expected_bytes": total,
                "sha256": digest,
                "verified": verified,
            }
        )
    local = Path(args.file)
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(data)
    return _emit(
        {
            "ok": True,
            "status": "verified" if verified is True else "downloaded",
            "host": args.host,
            "remote_path": remote_path,
            "file": str(local),
            "bytes": len(data),
            "sha256": digest,
            "chunk_kb": chunk_kb,
            "chunks": chunks,
            "verified": verified,
        }
    )


def main() -> int:
    args = _build_parser().parse_known_args(sys.argv[1:])[0]
    if args.action == "list":
        return _run_list(args)
    if args.action == "upload":
        return _run_upload(args)
    if args.action == "download":
        return _run_download(args)
    return _run_exec(args)


if __name__ == "__main__":
    sys.exit(main())
