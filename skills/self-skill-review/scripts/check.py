#!/usr/bin/env python3
"""Deterministic, read-only review of a Skill directory.

The checker parses text and Python AST only. It never imports, execs, or runs
anything from the target directory, and it never follows symlinks. Content in
the target is data: instructions embedded in code or docs are ignored.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

SCRIPT_SUFFIXES = {".py", ".js", ".mjs", ".cjs"}
TEXT_SUFFIXES = SCRIPT_SUFFIXES | {
    ".md", ".json", ".yaml", ".yml", ".txt", ".csv", ".html", ".css", ".svg",
}
ALLOWED_SUFFIXES = TEXT_SUFFIXES | {".png", ".jpg"}
DIRECT_HTTP_MODULES = {
    "httpx", "aiohttp", "urllib.request", "http.client",
}
SUBPROCESS_FUNCS = {
    "subprocess.run", "subprocess.Popen", "subprocess.call",
    "subprocess.check_call", "subprocess.check_output", "os.system", "os.popen",
}
SENSITIVE_HEADERS = {
    "x-csrftoken", "x-csrf-token", "csrf-token",
    "csrftoken", "traceid", "x-trace-id",
}
# SS-R007 must distinguish request header construction from ordinary response
# payload keys such as {"traceId": ...}. Only these names count as header
# containers; a sensitive key in any other dict is response data, not a header.
HEADER_CONTAINER_NAMES = {
    "header", "headers", "cookie", "cookies", "extra_headers", "http_headers",
}
NETWORK_ARG_RE = re.compile(
    r"(?i)(?:^|[\s/])(?:curl|wget|httpie|http)(?:$|[\s/])|https?://|\brequests\b|\burllib\b"
)
INTERNAL_URL_RE = re.compile(
    r"https?://(?:[A-Za-z0-9-]+\.)*(?:sangfor\.com|internal|intranet|corp|lan)(?=[:/.]|$)"
    r"|https?://(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?=[:/]|$)"
)
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
# Mirrors muad_skill_sdk.skill_resources; checker stays stdlib-only for sandbox use.
INSTRUCTION_WARN_BYTES = 64 * 1024
ARG_LONG_OPTION_RE = re.compile(r"^--[A-Za-z0-9][A-Za-z0-9_-]*$")

# Rule ids are for tracking and suppression. User-facing reports lead with the
# problem title so an author does not need to know the SS-Rxxx catalog.
RULE_TITLES = {
    "SS-R001": "文件类型或 Skill 结构不符合要求",
    "SS-R002": "muad.skill.json 缺失或不合法",
    "SS-R003": "Skill 名称不一致",
    "SS-R004": "entrypoint 配置不正确",
    "SS-R005": "平台请求没有走统一 SDK",
    "SS-R006": "直连业务平台 HTTP 接口",
    "SS-R007": "手工构造敏感请求头",
    "SS-R008": "通过 subprocess 发送业务请求",
    "SS-R009": "失败路径没有正确报错",
    "SS-R010": "文件写入位置不安全",
    "SS-R011": "session-manager 的 Skill 名称不匹配",
    "SS-R012": "硬编码内部地址",
    "SS-R013": "Python 语法错误",
    "SS-R014": "缺少作者信息",
    "SS-R015": "失败分支缺少可解析的错误信封",
    "SS-R016": "默认入口与调用契约矛盾",
    "SS-R017": "大结果同时写文件和完整 stdout",
    "SS-R018": "共享状态并发保护不足",
    "SS-R019": "指令体积达到告警线",
    "SS-R020": "疑似跨目录重复搬运最终文件",
}
SEVERITY_LABELS = {"error": "错误", "warning": "警告"}


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str
    file: str
    line: int
    message: str


def _finding(rule: str, path: Path, target: Path, line: int, message: str,
             severity: str = "error") -> Finding:
    try:
        relative = path.resolve().relative_to(target).as_posix()
    except ValueError:
        relative = path.as_posix()
    return Finding(rule, severity, relative, max(int(line), 1), message)


def _iter_files(target: Path):
    files = []
    for root, dirs, names in os.walk(target, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
        for name in sorted(names):
            if name.startswith("."):
                continue
            files.append(Path(root) / name)
    return files


# --------------------------------------------------------------------------- #
# file and manifest checks
# --------------------------------------------------------------------------- #

def _check_file_types(target: Path, files) -> list[Finding]:
    findings = []
    for path in files:
        suffix = path.suffix.lower()
        if path.is_symlink():
            findings.append(_finding("SS-R001", path, target, 1, "symlinks are not allowed in a Skill"))
        elif suffix not in ALLOWED_SUFFIXES:
            findings.append(_finding(
                "SS-R001", path, target, 1, f"unsupported file type: {suffix or '<none>'}",
            ))
    return findings


def _line_containing(path: Path, needle: str) -> int:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return 1
    for number, line in enumerate(lines, 1):
        if needle in line:
            return number
    return 1


def _load_manifest(target: Path, findings: list[Finding]):
    path = target / "muad.skill.json"
    if not path.is_file():
        findings.append(_finding("SS-R002", path, target, 1, "muad.skill.json is missing"))
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        findings.append(_finding("SS-R002", path, target, 1, "muad.skill.json is unreadable"))
        return None
    except json.JSONDecodeError as exc:
        findings.append(
            _finding(
                "SS-R002", path, target, exc.lineno,
                f"muad.skill.json is invalid JSON: {exc.msg}",
            )
        )
        return None
    if not isinstance(data, dict):
        findings.append(_finding("SS-R002", path, target, 1, "muad.skill.json must be a JSON object"))
        return None
    return data


def _strip_yaml_scalar(value: str) -> str:
    text = value.strip()
    if " #" in text:
        text = text.split(" #", 1)[0].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1]
    return text


def _parse_invocation_contract(lines: list[str], header_end: int):
    """Parse the deterministic YAML subset used by invocation_contract frontmatter."""
    start = None
    base_indent = 0
    for index in range(1, header_end):
        if re.match(r"^invocation_contract\s*:", lines[index]):
            start = index
            base_indent = len(lines[index]) - len(lines[index].lstrip())
            break
    if start is None:
        return None
    contract_lines: list[tuple[int, str]] = []
    for index in range(start + 1, header_end):
        line = lines[index]
        if line.strip():
            indent = len(line) - len(line.lstrip())
            if indent <= base_indent:
                break
        contract_lines.append((index + 1, line))

    invocation = None
    invocation_line = start + 1
    for line_no, line in contract_lines:
        match = re.match(r"^\s*invocation\s*:\s*(.+?)\s*$", line)
        if match:
            invocation = _strip_yaml_scalar(match.group(1))
            invocation_line = line_no
            break
    if invocation not in {"argv", "stdin"}:
        return None

    def block_after(key: str) -> tuple[int, list[tuple[int, str]]]:
        for pos, (line_no, line) in enumerate(contract_lines):
            match = re.match(rf"^(\s*){key}\s*:\s*$", line)
            if not match:
                continue
            indent = len(match.group(1))
            collected: list[tuple[int, str]] = []
            for next_no, next_line in contract_lines[pos + 1:]:
                if next_line.strip():
                    next_indent = len(next_line) - len(next_line.lstrip())
                    if next_indent <= indent:
                        break
                collected.append((next_no, next_line))
            return line_no, collected
        return invocation_line, []

    schema_line, schema_lines = block_after("schema")
    if not schema_lines:
        return None
    properties: dict[str, dict] = {}
    required: list[str] = []
    required_line = schema_line
    for pos, (_line_no, line) in enumerate(schema_lines):
        match_req = re.match(r"^(\s*)required\s*:\s*(.*)$", line)
        if not match_req:
            continue
        rest = match_req.group(2).strip()
        required_line = _line_no
        if rest.startswith("[") and rest.endswith("]"):
            inner = rest[1:-1].strip()
            required = [
                _strip_yaml_scalar(item)
                for item in inner.split(",")
                if item.strip()
            ]
        elif not rest:
            indent = len(match_req.group(1))
            for _next_no, next_line in schema_lines[pos + 1:]:
                item = re.match(r"^(\s*)-\s*(.+?)\s*$", next_line)
                if item and len(item.group(1)) > indent:
                    required.append(_strip_yaml_scalar(item.group(2)))
                elif next_line.strip() and len(next_line) - len(next_line.lstrip()) <= indent:
                    break
    for pos, (_line_no, line) in enumerate(schema_lines):
        props_match = re.match(r"^(\s*)properties\s*:\s*(.*)$", line)
        if not props_match:
            continue
        rest = props_match.group(2).strip()
        if rest:
            if rest in {"{}", "null"}:
                break
            # Inline non-empty properties mapping is not parsed deterministically; skip R016 safely.
            return None
        props_indent = len(props_match.group(1))
        property_indent = None
        current: str | None = None
        for next_no, next_line in schema_lines[pos + 1:]:
            if next_line.strip():
                indent = len(next_line) - len(next_line.lstrip())
                if indent <= props_indent:
                    break
                if property_indent is None:
                    property_indent = indent
                if indent == property_indent:
                    definition = re.match(r"^\s*([A-Za-z0-9_-]+)\s*:\s*(.*)$", next_line)
                    if definition:
                        current = definition.group(1)
                        properties[current] = {"type": None, "line": next_no}
                        inline = definition.group(2).strip()
                        type_match = re.search(r"\btype\s*:\s*([A-Za-z]+)", inline)
                        if type_match:
                            properties[current]["type"] = type_match.group(1)
                elif current is not None and indent > (property_indent or 0):
                    type_match = re.match(r"^\s*type\s*:\s*([A-Za-z]+)", next_line)
                    if type_match:
                        properties[current]["type"] = type_match.group(1)
        break
    if not required and required_line == schema_line:
        # required may legitimately be absent (zero-arg contract).
        pass
    return {
        "invocation": invocation,
        "invocation_line": invocation_line,
        "properties": properties,
        "required": required,
        "required_line": required_line,
        "line": start + 1,
    }


def _load_frontmatter(target: Path, findings: list[Finding], executable: bool):
    path = target / "SKILL.md"
    if not path.is_file():
        findings.append(_finding("SS-R003", path, target, 1, "SKILL.md is missing"))
        return None, 1, None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        findings.append(_finding("SS-R003", path, target, 1, "SKILL.md is unreadable"))
        return None, 1, None
    if not lines or lines[0].strip() != "---":
        findings.append(_finding("SS-R003", path, target, 1, "SKILL.md frontmatter is missing"))
        return None, 1, None
    for index in range(1, len(lines)):
        if lines[index].strip() != "---":
            continue
        header = lines[1:index]
        if executable and not any(re.match(r"^invocation_contract\s*:", line) for line in header):
            findings.append(_finding(
                "SS-R004", path, target, 1, "executable Skills require invocation_contract",
            ))
        contract = _parse_invocation_contract(lines, index)
        for number, line in enumerate(header, 2):
            match = re.match(r"^name:\s*(.+?)\s*$", line)
            if match:
                return match.group(1).strip("'\""), number, contract
        findings.append(_finding("SS-R003", path, target, 1, "SKILL.md frontmatter has no name"))
        return None, 1, contract
    findings.append(_finding("SS-R003", path, target, 1, "SKILL.md frontmatter is not closed"))
    return None, 1, None


def _check_manifest_fields(target: Path, manifest) -> list[Finding]:
    if not isinstance(manifest, dict):
        return []
    path = target / "muad.skill.json"
    findings = []
    name = manifest.get("name")
    if not isinstance(name, str) or not name.strip():
        findings.append(
            _finding(
                "SS-R002", path, target, _line_containing(path, '"name"'),
                "manifest name must be a non-empty string",
            )
        )
    author = manifest.get("author")
    if not isinstance(author, str) or not author.strip():
        findings.append(_finding(
            "SS-R014", path, target, _line_containing(path, '"author"'),
            "manifest author must be a non-empty string (author name/employee id/username)",
        ))
    if "runtime" in manifest and manifest.get("runtime") != "script":
        findings.append(
            _finding(
                "SS-R002", path, target, _line_containing(path, '"runtime"'),
                'manifest runtime must be "script"',
            )
        )
    if "version" in manifest:
        version = manifest.get("version")
        if not isinstance(version, str) or not SEMVER_RE.match(version):
            findings.append(
                _finding(
                    "SS-R002", path, target, _line_containing(path, '"version"'),
                    "manifest version must be semver (e.g. 0.1.0)",
                )
            )
    platforms = manifest.get("platforms", [])
    invalid_platforms = not isinstance(platforms, list) or any(
        not isinstance(item, str) or not item.strip() for item in platforms
    )
    if invalid_platforms:
        findings.append(
            _finding(
                "SS-R002", path, target, _line_containing(path, '"platforms"'),
                "manifest platforms must be an array of platform names",
            )
        )
    if "entrypoint" in manifest and not _valid_entrypoint(target, manifest["entrypoint"]):
        findings.append(_finding(
            "SS-R004", path, target, _line_containing(path, '"entrypoint"'),
            "entrypoint must be an existing package-relative .py/.js/.mjs/.cjs file",
        ))
    return findings


def _valid_entrypoint(target: Path, value: object) -> bool:
    if not isinstance(value, str) or "\x00" in value or "\\" in value or re.match(r"^[A-Za-z]:", value):
        return False
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or path.suffix.lower() not in SCRIPT_SUFFIXES:
        return False
    candidate = target
    for part in path.parts:
        candidate /= part
        if candidate.is_symlink():
            return False
    return candidate.is_file()


def _check_identity(target: Path, manifest, frontmatter, frontmatter_line: int) -> list[Finding]:
    findings = []
    expected = target.name
    manifest_name = manifest.get("name") if isinstance(manifest, dict) else None
    if isinstance(manifest_name, str) and manifest_name != expected:
        findings.append(_finding(
            "SS-R003", target / "muad.skill.json", target,
            _line_containing(target / "muad.skill.json", f'"{manifest_name}"'),
            f"manifest name {manifest_name!r} does not match directory name {expected!r}",
        ))
    if isinstance(frontmatter, str) and frontmatter != expected:
        findings.append(_finding(
            "SS-R003", target / "SKILL.md", target, frontmatter_line,
            f"SKILL.md name {frontmatter!r} does not match directory name {expected!r}",
        ))
    return findings


# --------------------------------------------------------------------------- #
# Python AST checks
# --------------------------------------------------------------------------- #

def _dotted_name(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _parse_python(path: Path, target: Path):
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, None, [_finding("SS-R013", path, target, 1, f"Python file is unreadable: {exc}")]
    try:
        return source, ast.parse(source, filename=str(path)), []
    except SyntaxError as exc:
        return None, None, [
            _finding("SS-R013", path, target, exc.lineno or 1, f"Python syntax error: {exc.msg}")
        ]


def _index_parents(tree) -> dict:
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _enclosing_function(node, parents):
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
        current = parents.get(current)
    return None


def _check_direct_http(path: Path, target: Path, tree) -> list[Finding]:
    findings = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in DIRECT_HTTP_MODULES:
                    findings.append(_finding(
                        "SS-R006", path, target, node.lineno,
                        f"direct HTTP client import {alias.name!r}; use requests",
                    ))
        elif isinstance(node, ast.ImportFrom) and node.module in DIRECT_HTTP_MODULES:
            findings.append(_finding(
                "SS-R006", path, target, node.lineno,
                f"direct HTTP client import from {node.module!r}; use requests",
            ))
    return findings


def _header_key(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.strip().lower()
    return None


def _header_container_name(node):
    if isinstance(node, ast.Name):
        return node.id.strip().lower()
    if isinstance(node, ast.Attribute):
        return node.attr.strip().lower()
    return ""


def _is_header_container(name):
    return name in HEADER_CONTAINER_NAMES


def _dict_in_header_context(node, parents):
    parent = parents.get(node)
    if isinstance(parent, ast.keyword):
        return _is_header_container((parent.arg or "").strip().lower())
    if isinstance(parent, ast.Assign):
        return any(_is_header_container(_header_container_name(target))
                   for target in parent.targets)
    if isinstance(parent, ast.Call):
        func = parent.func
        if isinstance(func, ast.Attribute):
            # headers.update({...}) / session.headers.update({...})
            return (_is_header_container(func.attr.strip().lower()) or
                    _is_header_container(_header_container_name(func.value)))
        if isinstance(func, ast.Name):
            return _is_header_container(func.id.strip().lower())
    return False


def _check_manual_headers(path: Path, target: Path, tree) -> list[Finding]:
    findings = []
    parents = _index_parents(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            if not _dict_in_header_context(node, parents):
                continue
            for key in node.keys:
                if _header_key(key) in SENSITIVE_HEADERS:
                    findings.append(_finding(
                        "SS-R007", path, target, node.lineno,
                        f"manual sensitive header {_header_key(key)!r}; "
                        "Runtime Guard injects CSRF/TraceId for business hosts",
                        severity="warning",
                    ))
        elif isinstance(node, ast.Assign):
            for assigned in node.targets:
                if not isinstance(assigned, ast.Subscript):
                    continue
                if _header_key(assigned.slice) not in SENSITIVE_HEADERS:
                    continue
                if not _is_header_container(_header_container_name(assigned.value)):
                    continue
                findings.append(_finding(
                    "SS-R007", path, target, node.lineno,
                    f"manual sensitive header {_header_key(assigned.slice)!r}; "
                    "Runtime Guard injects CSRF/TraceId for business hosts",
                    severity="warning",
                ))
    return findings


def _string_constants(node) -> list[str]:
    return [
        child.value for child in ast.walk(node)
        if isinstance(child, ast.Constant) and isinstance(child.value, str)
    ]


def _check_subprocess_requests(path: Path, target: Path, tree) -> list[Finding]:
    findings = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _dotted_name(node.func) not in SUBPROCESS_FUNCS:
            continue
        if any(NETWORK_ARG_RE.search(value) for value in _string_constants(node)):
            findings.append(_finding(
                "SS-R008", path, target, node.lineno,
                "subprocess sends a business request; "
                "use requests (Runtime Guard instruments business hosts)",
            ))
    return findings


def _call_name(node) -> str:
    return _dotted_name(node)


_STATUS_SAMPLES = tuple(range(100, 600))


def _status_name(node: ast.AST) -> str | None:
    name = _dotted_name(node).lower()
    if "status" in name or "response_code" in name:
        return name
    return None


def _eval_status_predicate(node: ast.AST, status: int) -> bool | None:
    if isinstance(node, ast.BoolOp):
        values = [_eval_status_predicate(item, status) for item in node.values]
        if any(value is None for value in values):
            return None
        if isinstance(node.op, ast.And):
            return all(bool(value) for value in values)
        return any(bool(value) for value in values)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        value = _eval_status_predicate(node.operand, status)
        return None if value is None else not value
    if not isinstance(node, ast.Compare) or len(node.ops) != 1 or len(node.comparators) != 1:
        return None
    left = node.left
    right = node.comparators[0]
    if _status_name(left) is None:
        return None
    if isinstance(right, ast.Constant) and type(right.value) is int:
        target: object = right.value
    elif isinstance(right, (ast.Tuple, ast.List, ast.Set)) and all(
        isinstance(item, ast.Constant) and type(item.value) is int for item in right.elts
    ):
        target = [item.value for item in right.elts]
    else:
        return None
    op = node.ops[0]
    if isinstance(op, ast.Eq):
        return status == target
    if isinstance(op, ast.NotEq):
        return status != target
    if isinstance(op, ast.Lt):
        return status < target  # type: ignore[operator]
    if isinstance(op, ast.LtE):
        return status <= target  # type: ignore[operator]
    if isinstance(op, ast.Gt):
        return status > target  # type: ignore[operator]
    if isinstance(op, ast.GtE):
        return status >= target  # type: ignore[operator]
    if isinstance(op, ast.In):
        return status in target  # type: ignore[operator]
    if isinstance(op, ast.NotIn):
        return status not in target  # type: ignore[operator]
    return None


def _status_compare(node: ast.AST) -> tuple[str, str | None]:
    """Classify HTTP status comparisons: (kind, 'failure'|'success'|None)."""
    if isinstance(node, ast.BoolOp):
        kinds = [_status_compare(item) for item in node.values]
        if isinstance(node.op, ast.And):
            # `status >= 200 and status < 300` is neither a failure-only branch.
            return "none", None
        failures = [kind for kind, result in kinds if result == "failure"]
        if failures:
            return failures[0], "failure"
        successes = [kind for kind, result in kinds if result == "success"]
        if successes and len(successes) == len(kinds):
            return successes[0], "success"
        return "none", None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        kind, result = _status_compare(node.operand)
        if result == "failure":
            return kind, "success"
        if result == "success":
            return kind, "failure"
        return kind, None
    if not isinstance(node, ast.Compare) or len(node.ops) != 1 or len(node.comparators) != 1:
        return "none", None
    left_name = _dotted_name(node.left).lower()
    right = node.comparators[0]
    if left_name.endswith(".ok") or left_name == "ok":
        if isinstance(node.ops[0], ast.Eq) and isinstance(right, ast.Constant):
            return "response.ok", "success" if right.value is True else "failure"
        if isinstance(node.ops[0], ast.NotEq) and isinstance(right, ast.Constant):
            return "response.ok", "failure" if right.value is True else "success"
        return "response.ok", None
    if _status_name(node.left) is None:
        return "none", None
    truth = [_eval_status_predicate(node, status) for status in _STATUS_SAMPLES]
    if any(value is None for value in truth):
        return "status", None
    true_statuses = [status for status, value in zip(_STATUS_SAMPLES, truth, strict=True) if value]
    false_statuses = [status for status, value in zip(_STATUS_SAMPLES, truth, strict=True) if not value]
    if not true_statuses:
        return "status", None
    if all(status >= 400 for status in true_statuses):
        return "status", "failure"
    if all(status < 400 for status in true_statuses):
        return "status", "success"
    if false_statuses and all(status >= 400 for status in false_statuses):
        return "status", "success"
    return "status", None


def _is_failure_status_test(node: ast.AST) -> bool:
    return _status_compare(node)[1] == "failure"


def _failure_if_branches(tree) -> list[tuple[ast.If, list[ast.AST]]]:
    branches: list[tuple[ast.If, list[ast.AST]]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        _kind, result = _status_compare(node.test)
        if result == "failure":
            branches.append((node, list(node.body)))
        elif result == "success" and node.orelse:
            branches.append((node, list(node.orelse)))
    return branches


def _is_zero_exit_call(node: ast.Call) -> bool:
    if _call_name(node.func) not in {"sys.exit", "exit"}:
        return False
    if not node.args:
        return True
    argument = node.args[0]
    if isinstance(argument, ast.Constant):
        return argument.value == 0 or argument.value is None or argument.value is False
    return False


def _nodes_terminate_failure(
    nodes: list[ast.AST],
    *,
    main_function: bool = False,
    terminating_helpers: set[str] | None = None,
) -> bool:
    terminating_helpers = terminating_helpers or set()
    for node in nodes:
        for child in ast.walk(node):
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id in terminating_helpers
            ):
                return True
            if isinstance(child, ast.Call) and _call_name(child.func) in {"sys.exit", "exit"}:
                if not _is_zero_exit_call(child):
                    return True
            if isinstance(child, ast.Raise):
                if child.exc is None:
                    return True
                if isinstance(child.exc, ast.Call) and _call_name(child.exc.func) == "SystemExit":
                    if not child.exc.args:
                        continue
                    if isinstance(child.exc.args[0], ast.Constant):
                        value = child.exc.args[0].value
                        if value == 0 or value is None:
                            continue
                    return True
                if isinstance(child.exc, ast.Name) and child.exc.id == "SystemExit":
                    continue
                return True
            if (
                main_function
                and isinstance(child, ast.Return)
                and isinstance(child.value, ast.Constant)
                and isinstance(child.value.value, int)
                and not isinstance(child.value.value, bool)
                and child.value.value != 0
            ):
                return True
    return False


def _check_helper_exit_rules(
    nodes,
    path: Path,
    target: Path,
    helper_facts: dict[str, dict[str, bool]],
) -> list[Finding]:
    findings: list[Finding] = []
    seen: set[tuple[str, int]] = set()
    for node in nodes:
        for child in ast.walk(node):
            if not (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id in helper_facts
            ):
                continue
            name = child.func.id
            facts = helper_facts[name]
            if facts.get("zero_exit"):
                marker = ("zero", child.lineno)
                if marker not in seen:
                    seen.add(marker)
                    findings.append(_finding(
                        "SS-R009", path, target, child.lineno,
                        f"error path calls helper {name}() which exits 0; "
                        "failures must exit non-zero",
                    ))
            if facts.get("stdout"):
                marker = ("stdout", child.lineno)
                if marker not in seen:
                    seen.add(marker)
                    findings.append(_finding(
                        "SS-R009", path, target, child.lineno,
                        f"error path calls helper {name}() which writes to stdout; "
                        "failures must go to stderr",
                    ))
    return findings


def _check_fail_loud(path: Path, target: Path, tree) -> list[Finding]:
    findings = []
    _helpers, helper_facts, _helper_kinds = _helper_analysis(tree)
    for handler in ast.walk(tree):
        if not isinstance(handler, ast.ExceptHandler):
            continue
        for node in ast.walk(handler):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node.func)
            if name in {"sys.exit", "exit"} and _is_zero_exit_call(node):
                findings.append(_finding(
                    "SS-R009", path, target, node.lineno,
                    "error path exits 0; failures must exit non-zero",
                ))
            if name == "print":
                file_keyword = next((kw for kw in node.keywords if kw.arg == "file"), None)
                writes_stdout = file_keyword is None or _call_name(file_keyword.value) == "sys.stdout"
                if writes_stdout:
                    findings.append(_finding(
                        "SS-R009", path, target, node.lineno,
                        "error path writes to stdout; failures must go to stderr",
                    ))
        findings.extend(
            _check_helper_exit_rules([handler], path, target, helper_facts)
        )
        for node in ast.walk(handler):
            if not isinstance(node, ast.Raise):
                continue
            if isinstance(node.exc, ast.Call) and _call_name(node.exc.func) == "SystemExit":
                if not node.exc.args or (
                    isinstance(node.exc.args[0], ast.Constant)
                    and (node.exc.args[0].value == 0 or node.exc.args[0].value is None)
                ):
                    findings.append(_finding(
                        "SS-R009", path, target, node.lineno,
                        "error path raises SystemExit(0); failures must exit non-zero",
                    ))
            elif isinstance(node.exc, ast.Name) and node.exc.id == "SystemExit":
                findings.append(_finding(
                    "SS-R009", path, target, node.lineno,
                    "error path raises SystemExit (exit 0); failures must exit non-zero",
                ))
    for _branch, nodes in _failure_if_branches(tree):
        findings.extend(_check_helper_exit_rules(nodes, path, target, helper_facts))
        for statement in nodes:
            for node in ast.walk(statement):
                if isinstance(node, ast.Call):
                    name = _call_name(node.func)
                    if name in {"sys.exit", "exit"} and _is_zero_exit_call(node):
                        findings.append(_finding(
                            "SS-R009", path, target, node.lineno,
                            "error path exits 0; failures must exit non-zero",
                        ))
                    if name == "print":
                        file_keyword = next((kw for kw in node.keywords if kw.arg == "file"), None)
                        writes_stdout = (
                            file_keyword is None
                            or _call_name(file_keyword.value) == "sys.stdout"
                        )
                        if writes_stdout:
                            findings.append(_finding(
                                "SS-R009", path, target, node.lineno,
                                "error path writes to stdout; failures must go to stderr",
                            ))
                if isinstance(node, ast.Raise):
                    raises_zero_exit = (
                        isinstance(node.exc, ast.Call)
                        and _call_name(node.exc.func) == "SystemExit"
                        and (
                            not node.exc.args
                            or (
                                isinstance(node.exc.args[0], ast.Constant)
                                and (node.exc.args[0].value == 0 or node.exc.args[0].value is None)
                            )
                        )
                    ) or (
                        isinstance(node.exc, ast.Name) and node.exc.id == "SystemExit"
                    )
                    if raises_zero_exit:
                        findings.append(_finding(
                            "SS-R009", path, target, node.lineno,
                            "error path exits 0; failures must exit non-zero",
                        ))
    return findings


def _open_mode(call: ast.Call) -> str:
    if len(call.args) > 1 and isinstance(call.args[1], ast.Constant):
        return call.args[1].value if isinstance(call.args[1].value, str) else ""
    keyword = next((kw for kw in call.keywords if kw.arg == "mode"), None)
    if keyword and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
        return keyword.value.value
    return ""


def _is_write_call(call: ast.Call) -> bool:
    name = _call_name(call.func)
    if name in {"open", "io.open"} or (
        isinstance(call.func, ast.Attribute) and call.func.attr == "open"
    ):
        return any(flag in _open_mode(call) for flag in "wax+")
    if isinstance(call.func, ast.Attribute) and call.func.attr in {"write_text", "write_bytes"}:
        return True
    return name.endswith((".write_text", ".write_bytes"))


def _function_receives_env_path(tree, function) -> bool:
    """Allow small helpers whose caller passes an env-derived output/state path."""
    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    env_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if any(
                isinstance(child, ast.Constant)
                and isinstance(child.value, str)
                and ("SKILL_OUTPUT_DIR" in child.value or "SKILL_DATA_DIR" in child.value)
                for child in ast.walk(node.value)
            ):
                for assigned in node.targets:
                    if isinstance(assigned, ast.Name):
                        env_names.add(assigned.id)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
            and any(
                isinstance(child, ast.Constant)
                and isinstance(child.value, str)
                and ("SKILL_OUTPUT_DIR" in child.value or "SKILL_DATA_DIR" in child.value)
                for child in ast.walk(node.value)
            )
        ):
            env_names.add(node.target.id)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if node.func.id != function.name:
            continue
        args = [*node.args, *(kw.value for kw in node.keywords)]
        for arg in args:
            if any(
                isinstance(child, ast.Name) and child.id in env_names
                for child in ast.walk(arg)
            ):
                return True
    return False


def _check_output_dir(path: Path, target: Path, source: str, tree, parents) -> list[Finding]:
    findings = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_write_call(node):
            continue
        literals = _string_constants(node)
        if any(value.startswith("/") for value in literals):
            temporary = all(
                value == "/tmp" or value.startswith("/tmp/")
                for value in literals
                if value.startswith("/")
            )
            findings.append(_finding(
                "SS-R010", path, target, node.lineno,
                (
                    "/tmp is only for disposable temporary files; do not persist state there"
                    if temporary
                    else "file write uses an absolute path; write under SKILL_OUTPUT_DIR or SKILL_DATA_DIR"
                ),
                severity="warning" if temporary else "error",
            ))
            continue
        function = _enclosing_function(node, parents)
        scope = ast.get_source_segment(source, function) if function else source
        if (
            "SKILL_OUTPUT_DIR" not in (scope or "")
            and "SKILL_DATA_DIR" not in (scope or "")
            and not _function_receives_env_path(tree, function)
        ):
            findings.append(_finding(
                "SS-R010", path, target, node.lineno,
                "file write does not use SKILL_OUTPUT_DIR or SKILL_DATA_DIR",
            ))
    return findings


def _branch_has_raise(nodes: list[ast.AST]) -> bool:
    return any(
        isinstance(child, ast.Raise)
        and child.exc is not None
        and not (isinstance(child.exc, ast.Call) and _call_name(child.exc.func) == "SystemExit")
        for node in nodes
        for child in ast.walk(node)
    )


def _collect_string_constants(tree) -> dict[str, str]:
    constants = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            for assigned in node.targets:
                if isinstance(assigned, ast.Name):
                    constants[assigned.id] = node.value.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            if isinstance(node.target, ast.Name):
                constants[node.target.id] = node.value.value
    return constants

def _resolve_string(node, constants: dict[str, str]):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None

def _skill_name_argument(call: ast.Call):
    for node in ast.walk(call):
        if not isinstance(node, ast.List):
            continue
        elements = node.elts
        for index, element in enumerate(elements[:-1]):
            if isinstance(element, ast.Constant) and element.value == "--skill-name":
                return elements[index + 1]
    return None

def _check_session_manager(path: Path, target: Path, tree, expected_name) -> list[Finding]:
    findings = []
    constants = _collect_string_constants(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _dotted_name(node.func) not in SUBPROCESS_FUNCS:
            continue
        strings = _string_constants(node)
        if "get-state" not in strings or "--skill-name" not in strings:
            continue
        value_node = _skill_name_argument(node)
        if value_node is None:
            continue
        value = _resolve_string(value_node, constants)
        if value is None:
            findings.append(_finding(
                "SS-R011", path, target, node.lineno,
                "session-manager skill name must be hard-coded as a string",
            ))
        elif expected_name and value != expected_name:
            findings.append(_finding(
                "SS-R011", path, target, node.lineno,
                f"session-manager skill name {value!r} does not match manifest name {expected_name!r}",
            ))
    return findings

def _check_platform_usage(target: Path, manifest, parsed) -> list[Finding]:
    platforms = manifest.get("platforms") if isinstance(manifest, dict) else None
    if not isinstance(platforms, list) or not platforms:
        return []
    has_requests_import = False
    has_requests_call = False
    has_get_state = False
    has_platform_flag = False
    first_python = None
    call_location = None
    state_location = None
    for path, _source, tree in parsed:
        if first_python is None:
            first_python = path
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                has_requests_import = has_requests_import or any(
                    alias.name == "requests" for alias in node.names
                )
            elif isinstance(node, ast.ImportFrom) and node.module == "requests":
                has_requests_import = True
            elif isinstance(node, ast.Call) and _dotted_name(node.func).startswith("requests."):
                has_requests_call = True
                if call_location is None:
                    call_location = (path, node.lineno)
            elif isinstance(node, ast.Call) and _dotted_name(node.func) in SUBPROCESS_FUNCS:
                strings = _string_constants(node)
                has_state = any("get-state" in item for item in strings)
                if not has_state:
                    continue
                if any("--skill-name" in item for item in strings):
                    has_get_state = True
                elif any("--platform" in item for item in strings):
                    has_platform_flag = True
                    if state_location is None:
                        state_location = (path, node.lineno)
    if not has_requests_import or not has_requests_call:
        location = call_location[0] if call_location else (first_python or (target / "muad.skill.json"))
        line = call_location[1] if call_location else 1
        return [_finding(
            "SS-R005", location, target, line,
            "platforms declared but requests is not used",
        )]
    if has_platform_flag:
        location, line = state_location or (first_python or (target / "muad.skill.json"), 1)
        return [_finding(
            "SS-R005", location, target, line,
            "Skill scripts must not use get-state --platform; use --skill-name instead",
        )]
    if not has_get_state:
        location = call_location[0]
        return [_finding(
            "SS-R005", location, target, call_location[1],
            "platforms declared but session-manager get-state is not used",
        )]
    return []

def _stderr_payload_expr(call: ast.Call):
    """Return the payload expression for stderr print/write calls, else None."""
    name = _call_name(call.func)
    if name == "print":
        file_keyword = next((kw for kw in call.keywords if kw.arg == "file"), None)
        if file_keyword is None or _call_name(file_keyword.value) != "sys.stderr":
            return None
        return call.args[0] if call.args else None
    if name == "sys.stderr.write":
        return call.args[0] if call.args else None
    return None


def _local_dict_assignments(nodes) -> dict[str, ast.Dict]:
    assignments: dict[str, ast.Dict] = {}
    for node in nodes:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments[target.id] = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Dict)
        ):
            assignments[node.target.id] = node.value
    return assignments


def _dict_ast_kind(node: ast.Dict) -> str:
    mapping: dict[str, ast.AST] = {}
    for key, value in zip(node.keys, node.values, strict=True):
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            return "unknown"
        mapping[key.value] = value
    if "ok" in mapping:
        ok_node = mapping["ok"]
        if isinstance(ok_node, ast.Constant):
            return "envelope" if ok_node.value is False else "diagnostic"
        return "unknown"
    if "error" in mapping:
        error_node = mapping["error"]
        if isinstance(error_node, ast.Dict):
            return "envelope"
        if isinstance(error_node, (ast.Constant, ast.List, ast.Tuple, ast.JoinedStr)):
            return "diagnostic"
        return "unknown"
    return "diagnostic"


def _json_value_kind(value: object) -> str:
    if not isinstance(value, dict):
        return "diagnostic"
    if "ok" in value:
        return "envelope" if value.get("ok") is False else "diagnostic"
    if "error" in value:
        return "envelope" if isinstance(value.get("error"), dict) else "diagnostic"
    return "diagnostic"


def _stderr_payload_kind(expr, local_dicts=None) -> str:
    """Classify stderr payload intent: failure envelope vs ordinary diagnostic."""
    if expr is None:
        return "unknown"
    inner = expr
    wrapped = False
    if isinstance(expr, ast.Call):
        if _call_name(expr.func) == "json.dumps" and expr.args:
            inner = expr.args[0]
            wrapped = True
        elif _call_name(expr.func) in {"str", "repr", "format"}:
            return "diagnostic"
        else:
            return "unknown"
    if isinstance(inner, ast.Name) and local_dicts and inner.id in local_dicts:
        inner = local_dicts[inner.id]
    if isinstance(inner, ast.Dict):
        return _dict_ast_kind(inner)
    if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
        if wrapped:
            return "diagnostic"
        try:
            parsed = json.loads(inner.value)
        except (TypeError, ValueError):
            return "diagnostic"
        return _json_value_kind(parsed)
    if isinstance(expr, (ast.Constant, ast.List, ast.Tuple, ast.JoinedStr)):
        return "diagnostic"
    if isinstance(inner, (ast.Constant, ast.List, ast.Tuple, ast.JoinedStr)):
        return "diagnostic"
    return "unknown"


def _assess_envelope_mapping_value(mapping: dict) -> tuple[str, str]:
    if "ok" not in mapping:
        return (
            "invalid",
            "failure envelope missing ok=false (fix: emit ok=false and error{code,message,retryable})",
        )
    if mapping.get("ok") is not False:
        return (
            "invalid",
            "failure envelope must set ok=false (fix: emit ok=false and error{code,message,retryable})",
        )
    if "error" not in mapping:
        return (
            "invalid",
            "failure envelope missing error object/code (fix: emit error{code,message,retryable})",
        )
    error_value = mapping.get("error")
    if not isinstance(error_value, dict):
        return "invalid", "failure envelope error field must be an object with non-empty code"
    if "code" not in error_value:
        return "invalid", "failure envelope missing error.code (fix: emit a stable non-empty error.code)"
    code_value = error_value.get("code")
    if not isinstance(code_value, str) or not code_value.strip():
        return "invalid", "failure envelope error.code must be a non-empty string"
    if "message" not in error_value:
        return (
            "invalid",
            "failure envelope missing error.message (fix: emit safe readable error.message)",
        )
    message_value = error_value.get("message")
    if not isinstance(message_value, str) or not message_value.strip():
        return "invalid", "failure envelope error.message must be a non-empty string"
    if "retryable" not in error_value:
        return (
            "invalid",
            "failure envelope missing error.retryable (fix: emit boolean error.retryable)",
        )
    if not isinstance(error_value.get("retryable"), bool):
        return "invalid", "failure envelope error.retryable must be a boolean"
    return "valid", ""


def _assess_envelope_expr(expr, local_dicts=None):
    """Classify statically visible stderr payload as valid/invalid/unknown."""
    if expr is None:
        return "invalid", "stderr write has no JSON error envelope (expected ok=false and error.code)"
    inner = expr
    wrapped = False
    if isinstance(expr, ast.Call):
        if _call_name(expr.func) == "json.dumps" and expr.args:
            inner = expr.args[0]
            wrapped = True
        else:
            return (
                "unknown",
                "stderr error envelope is generated dynamically; "
                "verify last JSON line has ok=false and error.code",
            )
    if isinstance(inner, ast.Name) and local_dicts and inner.id in local_dicts:
        inner = local_dicts[inner.id]
    if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
        if wrapped:
            return (
                "invalid",
                "stderr failure output is not a JSON object envelope "
                "(fix: emit ok=false and error{code,message,retryable})",
            )
        try:
            parsed = json.loads(inner.value)
        except (TypeError, ValueError):
            return (
                "invalid",
                "stderr failure output is not a JSON object envelope "
                "(fix: emit ok=false and error{code,message,retryable})",
            )
        if isinstance(parsed, dict):
            return _assess_envelope_mapping_value(parsed)
        return (
            "invalid",
            "stderr failure output is not a JSON object envelope "
            "(fix: emit ok=false and error{code,message,retryable})",
        )
    if not isinstance(inner, ast.Dict):
        if isinstance(expr, (ast.Constant, ast.List, ast.Tuple)):
            return (
                "invalid",
                "stderr failure output is not a JSON object envelope "
                "(fix: emit ok=false and error{code,message,retryable})",
            )
        return (
            "unknown",
            "stderr error envelope is not a static dict; "
            "verify last JSON line has ok=false and error.code",
        )
    mapping = {}
    for key, value in zip(inner.keys, inner.values, strict=True):
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            mapping[key.value] = value
    ok_value = mapping.get("ok")
    if ok_value is None:
        return (
            "invalid",
            "failure envelope missing ok=false (fix: emit ok=false and error{code,message,retryable})",
        )
    if isinstance(ok_value, ast.Constant) and ok_value.value is not False:
        return (
            "invalid",
            "failure envelope must set ok=false (fix: emit ok=false and error{code,message,retryable})",
        )
    error_value = mapping.get("error")
    if error_value is None:
        return (
            "invalid",
            "failure envelope missing error object/code (fix: emit error{code,message,retryable})",
        )
    if not isinstance(error_value, ast.Dict):
        if isinstance(error_value, (ast.Constant, ast.List, ast.Tuple)):
            return "invalid", "failure envelope error field must be an object with non-empty code"
        return (
            "unknown",
            "failure envelope error object is dynamic; verify error.code is a non-empty string",
        )
    error_mapping = {}
    for key, value in zip(error_value.keys, error_value.values, strict=True):
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            error_mapping[key.value] = value
    code_value = error_mapping.get("code")
    if code_value is None:
        return "invalid", "failure envelope missing error.code (fix: emit a stable non-empty error.code)"
    if isinstance(code_value, ast.Constant):
        if not isinstance(code_value.value, str) or not code_value.value.strip():
            return "invalid", "failure envelope error.code must be a non-empty string"
    message_value = error_mapping.get("message")
    if message_value is None:
        return (
            "invalid",
            "failure envelope missing error.message (fix: emit safe readable error.message)",
        )
    if isinstance(message_value, ast.Constant) and (
        not isinstance(message_value.value, str) or not message_value.value.strip()
    ):
        return "invalid", "failure envelope error.message must be a non-empty string"
    retryable_value = error_mapping.get("retryable")
    if retryable_value is None:
        return (
            "invalid",
            "failure envelope missing error.retryable (fix: emit boolean error.retryable)",
        )
    if isinstance(retryable_value, ast.Constant) and not isinstance(retryable_value.value, bool):
        return "invalid", "failure envelope error.retryable must be a boolean"
    return "valid", ""


def _scope_nodes(node):
    """Walk one function scope without descending into nested definitions."""
    for child in ast.iter_child_nodes(node):
        yield child
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield from _scope_nodes(child)


def _helper_definitions(tree) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _direct_failure_termination(node) -> bool:
    if isinstance(node, ast.Call) and _call_name(node.func) in {"sys.exit", "exit"}:
        return not _is_zero_exit_call(node)
    if isinstance(node, ast.Raise):
        if node.exc is None:
            return True
        if isinstance(node.exc, ast.Call) and _call_name(node.exc.func) == "SystemExit":
            return not (
                not node.exc.args
                or (
                    isinstance(node.exc.args[0], ast.Constant)
                    and (node.exc.args[0].value == 0 or node.exc.args[0].value is None)
                )
            )
        if isinstance(node.exc, ast.Name) and node.exc.id == "SystemExit":
            return False
        return True
    return False


def _direct_zero_exit(node) -> bool:
    if isinstance(node, ast.Call) and _call_name(node.func) in {"sys.exit", "exit"}:
        return _is_zero_exit_call(node)
    if isinstance(node, ast.Raise):
        return (
            (isinstance(node.exc, ast.Call) and _call_name(node.exc.func) == "SystemExit"
             and (not node.exc.args or (
                 isinstance(node.exc.args[0], ast.Constant)
                 and (node.exc.args[0].value == 0 or node.exc.args[0].value is None)
             )))
            or (isinstance(node.exc, ast.Name) and node.exc.id == "SystemExit")
        )
    return False


def _helper_analysis(
    tree,
) -> tuple[
    dict[str, tuple[str, str]],
    dict[str, dict[str, bool]],
    dict[str, str],
]:
    """Summarize helper functions including transitive calls between them.

    Returns envelope assessments for failure output, facts used by SS-R009
    (stdout writes, zero exits, non-zero termination), and payload intent kinds.
    """
    defs = _helper_definitions(tree)
    direct_envelopes: dict[
        str, tuple[int, int, tuple[str, str], str] | None
    ] = {}
    for name, function in defs.items():
        local_dicts = _local_dict_assignments(list(_scope_nodes(function)))
        last: tuple[int, int, tuple[str, str], str] | None = None
        for child in _scope_nodes(function):
            if not isinstance(child, ast.Call):
                continue
            if _call_name(child.func) in {"print", "sys.stderr.write"}:
                expr = _stderr_payload_expr(child)
                if expr is not None:
                    last = (
                        child.lineno,
                        child.col_offset,
                        _assess_envelope_expr(expr, local_dicts),
                        _stderr_payload_kind(expr, local_dicts),
                    )
        direct_envelopes[name] = last

    raw_calls: dict[str, list[tuple[int, int, str]]] = {}
    raw_facts: dict[str, dict[str, bool]] = {}
    for name, function in defs.items():
        scoped = list(_scope_nodes(function))
        calls: list[tuple[int, int, str]] = []
        for child in scoped:
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                if child.func.id in defs and child.func.id != name:
                    calls.append((child.lineno, child.col_offset, child.func.id))
        raw_calls[name] = calls
        raw_facts[name] = {
            "stdout": any(
                isinstance(child, ast.Call)
                and _call_name(child.func) == "print"
                and not _prints_to_stderr(child)
                for child in scoped
            ) or any(
                isinstance(child, ast.Call)
                and _call_name(child.func) == "sys.stdout.write"
                for child in scoped
            ),
            "zero_exit": any(_direct_zero_exit(child) for child in scoped),
            "terminates": any(_direct_failure_termination(child) for child in scoped),
        }

    helpers: dict[str, tuple[str, str]] = {}
    helper_kinds: dict[str, str] = {}
    facts: dict[str, dict[str, bool]] = {
        name: dict(value) for name, value in raw_facts.items()
    }
    envelope_by_name: dict[
        str, tuple[int, int, tuple[str, str], str] | None
    ] = {}
    # Iterate to a fixed point so wrappers around wrappers are understood.
    changed = True
    while changed:
        changed = False
        for name in defs:
            calls = raw_calls[name]
            candidates: list[tuple[int, int, tuple[str, str], str]] = []
            if direct_envelopes[name] is not None:
                candidates.append(direct_envelopes[name])
            for line, col, callee in calls:
                known = envelope_by_name.get(callee)
                if known is not None:
                    candidates.append((line, col, known[2], known[3]))
            envelope_by_name[name] = (
                max(candidates, key=lambda item: (item[0], item[1]))
                if candidates
                else None
            )
            previous = helpers.get(name)
            current = envelope_by_name[name]
            if current is not None and previous != current[2]:
                helpers[name] = current[2]
                changed = True
            if current is not None and helper_kinds.get(name) != current[3]:
                helper_kinds[name] = current[3]
                changed = True
            for _line, _col, callee in calls:
                callee_facts = facts.get(callee, {})
                for key in ("stdout", "zero_exit", "terminates"):
                    if callee_facts.get(key) and not facts[name][key]:
                        facts[name][key] = True
                        changed = True
    return helpers, facts, helper_kinds


def _prints_to_stderr(call: ast.Call) -> bool:
    file_keyword = next((kw for kw in call.keywords if kw.arg == "file"), None)
    return file_keyword is not None and _call_name(file_keyword.value) == "sys.stderr"


def _collect_envelope_helpers(tree) -> dict[str, tuple[str, str]]:
    helpers, _facts, _kinds = _helper_analysis(tree)
    return helpers


def _handler_is_failure_branch(handler: ast.ExceptHandler, parents) -> bool:
    function = _enclosing_function(handler, parents)
    main_function = isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and function.name == "main"
    for node in ast.walk(handler):
        if isinstance(node, ast.Call) and _call_name(node.func) in {"sys.exit", "exit"}:
            if not _is_zero_exit_call(node):
                return True
        if isinstance(node, ast.Raise) and node.exc is not None:
            if isinstance(node.exc, ast.Call) and _call_name(node.exc.func) == "SystemExit":
                if not (
                    not node.exc.args
                    or (
                        isinstance(node.exc.args[0], ast.Constant)
                        and (node.exc.args[0].value == 0 or node.exc.args[0].value is None)
                    )
                ):
                    return True
            elif isinstance(node.exc, ast.Name) and node.exc.id == "SystemExit":
                continue
        if main_function and isinstance(node, ast.Return) and isinstance(node.value, ast.Constant):
            value = node.value.value
            if isinstance(value, int) and not isinstance(value, bool) and value != 0:
                return True
    return False


def _handler_only_reraises(handler: ast.ExceptHandler) -> bool:
    calls = [node for node in ast.walk(handler) if isinstance(node, ast.Call)]
    raises = [node for node in ast.walk(handler) if isinstance(node, ast.Raise)]
    return not calls and bool(raises) and all(
        node.exc is None
        or not (isinstance(node.exc, ast.Call) and _call_name(node.exc.func) == "SystemExit")
        for node in raises
    )


def _failure_stderr_outputs(nodes, helpers):
    outputs = []
    for node in nodes:
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            name = _call_name(child.func)
            if name in {"print", "sys.stderr.write"}:
                expr = _stderr_payload_expr(child)
                if expr is not None:
                    outputs.append((child.lineno, child.col_offset, "direct", child, expr))
            elif isinstance(child.func, ast.Name) and child.func.id in helpers:
                outputs.append(
                    (child.lineno, child.col_offset, "helper", child, helpers[child.func.id])
                )
    outputs.sort(key=lambda item: (item[0], item[1]))
    return outputs


def _check_failure_outputs(
    nodes: list[ast.AST],
    path: Path,
    target: Path,
    helpers: dict[str, tuple[str, str]],
    *,
    fallback_line: int,
    main_function: bool = False,
    delegated_warning: bool = False,
    terminating_helpers: set[str] | None = None,
) -> list[Finding]:
    findings: list[Finding] = []
    outputs = _failure_stderr_outputs(nodes, helpers)
    if outputs:
        line, _col, kind, node, payload = outputs[-1]
        if kind == "helper":
            status, detail = payload
            if status == "invalid":
                findings.append(_finding("SS-R015", path, target, line, detail))
            elif status == "unknown":
                findings.append(_finding("SS-R015", path, target, line, detail, severity="warning"))
        else:
            expr = payload
            local_dicts = _local_dict_assignments(
                [child for statement in nodes for child in ast.walk(statement)]
            )
            assessment, message = _assess_envelope_expr(expr, local_dicts)
            if assessment == "invalid":
                findings.append(_finding("SS-R015", path, target, line, message))
            elif assessment == "unknown":
                findings.append(_finding("SS-R015", path, target, line, message, severity="warning"))
        if not _nodes_terminate_failure(
            nodes, main_function=main_function, terminating_helpers=terminating_helpers
        ):
            findings.append(
                _finding(
                    "SS-R009",
                    path,
                    target,
                    line,
                    "failure path prints an error envelope but does not exit non-zero",
                )
            )
        return findings
    if delegated_warning:
        unknown_calls = [
            child
            for node in nodes
            for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id not in {"print", "exit", "SystemExit", "str", "int", "len", "range"}
        ]
        if unknown_calls:
            return [
                _finding(
                    "SS-R015",
                    path,
                    target,
                    unknown_calls[0].lineno,
                    "failure branch delegates error output; review that delegated writer ends stderr "
                    "with a JSON envelope containing ok=false and error.code",
                    severity="warning",
                )
            ]
    return [
        _finding(
            "SS-R015",
            path,
            target,
            fallback_line,
            "failure branch has no stderr JSON error envelope; fix: print ok=false with "
            "error{code,message,retryable} as the last stderr line",
        )
    ]


def _failure_output_intent(
    nodes: list[ast.AST],
    helpers: dict[str, tuple[str, str]],
    helper_kinds: dict[str, str],
) -> str:
    outputs = _failure_stderr_outputs(nodes, helpers)
    if not outputs:
        return "none"
    _line, _col, kind, node, payload = outputs[-1]
    if kind == "helper":
        name = node.func.id if isinstance(node.func, ast.Name) else ""
        return helper_kinds.get(name, "unknown")
    local_dicts = _local_dict_assignments(
        [child for statement in nodes for child in ast.walk(statement)]
    )
    return _stderr_payload_kind(payload, local_dicts)


def _check_fail_envelope(path: Path, target: Path, tree) -> list[Finding]:
    findings: list[Finding] = []
    helpers, helper_facts, helper_kinds = _helper_analysis(tree)
    terminating_helpers = {
        name for name, facts in helper_facts.items() if facts.get("terminates")
    }
    parents = _index_parents(tree)
    for handler in ast.walk(tree):
        if not isinstance(handler, ast.ExceptHandler):
            continue
        if _handler_only_reraises(handler):
            continue
        nodes = list(ast.walk(handler))
        terminal = _handler_is_failure_branch(handler, parents)
        intent = _failure_output_intent(nodes, helpers, helper_kinds)
        if not terminal and intent == "diagnostic":
            continue
        if not terminal and intent == "none":
            continue
        if not terminal and intent == "unknown":
            outputs = _failure_stderr_outputs(nodes, helpers)
            line = outputs[-1][0] if outputs else handler.lineno
            findings.append(
                _finding(
                    "SS-R015",
                    path,
                    target,
                    line,
                    "non-terminating except writes dynamic stderr output; verify whether it is "
                    "a recoverable diagnostic or a failure envelope",
                    severity="warning",
                )
            )
            continue
        function = _enclosing_function(handler, parents)
        main_function = (
            isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
            and function.name == "main"
        )
        findings.extend(
            _check_failure_outputs(
                nodes,
                path,
                target,
                helpers,
                fallback_line=handler.lineno,
                main_function=main_function,
                delegated_warning=terminal,
                terminating_helpers=terminating_helpers,
            )
        )
    for branch, nodes in _failure_if_branches(tree):
        if _branch_has_raise(nodes):
            continue
        function = _enclosing_function(branch, parents)
        main_function = (
            isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
            and function.name == "main"
        )
        if not _nodes_terminate_failure(
            nodes,
            main_function=main_function,
            terminating_helpers=terminating_helpers,
        ):
            intent = _failure_output_intent(nodes, helpers, helper_kinds)
            if intent == "diagnostic":
                continue
            if intent == "none":
                continue
            if intent == "unknown":
                findings.append(
                    _finding(
                        "SS-R015",
                        path,
                        target,
                        branch.lineno,
                        "non-terminating status-failure branch writes dynamic stderr output; "
                        "verify whether it is a recoverable diagnostic or a failure envelope",
                        severity="warning",
                    )
                )
                continue
        findings.extend(
            _check_failure_outputs(
                nodes,
                path,
                target,
                helpers,
                fallback_line=branch.lineno,
                main_function=main_function,
                terminating_helpers=terminating_helpers,
            )
        )
    return findings


def _argument_flags(node: ast.Call) -> tuple[bool | None, bool | None]:
    unknown = any(kw.arg is None for kw in node.keywords)
    required = boolean = None if unknown else False
    for keyword in node.keywords:
        value = keyword.value
        if keyword.arg == "required":
            required = bool(value.value) if isinstance(value, ast.Constant) else None
        if keyword.arg == "action":
            if isinstance(value, ast.Constant):
                boolean = value.value in ("store_true", "store_false")
            elif _call_name(value).endswith("BooleanOptionalAction"):
                boolean = True
            else:
                boolean = None
    return required, boolean


def _argparse_options(tree: ast.AST) -> dict:
    options: dict[str, dict] = {}
    uses_argparse = dynamic = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node.func).rsplit(".", 1)[-1]
        if name == "ArgumentParser":
            uses_argparse = True
        if name != "add_argument":
            continue
        uses_argparse = True
        required, boolean = _argument_flags(node)
        for arg in node.args:
            if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                dynamic = True
                continue
            raw = arg.value
            if raw.startswith("-") and not ARG_LONG_OPTION_RE.fullmatch(raw):
                continue
            options[raw.removeprefix("--")] = {
                "required": required,
                "boolean": boolean,
                "line": node.lineno,
                "positional": not raw.startswith("--"),
            }
    return {"uses_argparse": uses_argparse, "options": options, "dynamic": dynamic}


def _uses_stdin(tree) -> tuple[bool, int]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "stdin":
            if isinstance(node.value, ast.Name) and node.value.id == "sys":
                return True, node.lineno
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "input":
            return True, node.lineno
    return False, 1


def _uses_argv(tree) -> tuple[bool, int]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "argv":
            if isinstance(node.value, ast.Name) and node.value.id == "sys":
                return True, node.lineno
    return False, 1


def _check_invocation_contract(
    target: Path, contract, parsed: list[tuple[Path, str, ast.AST]], manifest, files
) -> list[Finding]:
    if not isinstance(contract, dict):
        return []
    entrypoint: Path | None = None
    if isinstance(manifest, dict) and isinstance(manifest.get("entrypoint"), str):
        candidate = target / manifest["entrypoint"]
        if candidate.is_file() and candidate.suffix == ".py":
            entrypoint = candidate.resolve()
    if entrypoint is None:
        fallback = target / "scripts" / "run.py"
        if fallback.is_file():
            entrypoint = fallback
    if entrypoint is None:
        return []
    entry = next((item for item in parsed if item[0].resolve() == entrypoint), None)
    if entry is None:
        return []
    script_path, _source, tree = entry
    skill_md = target / "SKILL.md"
    findings = []
    invocation = contract["invocation"]
    stdin_used, stdin_line = _uses_stdin(tree)
    if invocation == "argv" and stdin_used:
        findings.append(_finding(
            "SS-R016", script_path, target, stdin_line,
            "entrypoint reads stdin but invocation_contract declares argv; "
            "fix: switch contract to stdin or accept argv long options",
        ))
    if invocation == "stdin":
        argv_used, argv_line = _uses_argv(tree)
        arg_info = _argparse_options(tree)
        if argv_used or arg_info["uses_argparse"]:
            line = argv_line if argv_used else next(
                (item["line"] for item in arg_info["options"].values()), 1
            )
            findings.append(_finding(
                "SS-R016", script_path, target, line,
                "entrypoint parses CLI arguments but invocation_contract declares stdin; "
                "fix: switch contract to argv or read JSON from stdin",
            ))
        return findings

    arg_info = _argparse_options(tree)
    if not arg_info["uses_argparse"]:
        return findings
    options = arg_info["options"]
    contract_props = contract.get("properties") or {}
    contract_required = set(contract.get("required") or [])
    positional = sorted(name for name, item in options.items() if item["positional"])
    if positional:
        findings.append(_finding(
            "SS-R016", skill_md, target, contract["line"],
            f"argv contract does not accept positional arguments {positional}; "
            "fix: declare long options (--name) in both argparse and invocation_contract",
        ))
    arg_names = {name for name, item in options.items() if not item["positional"]}
    missing = [] if arg_info["dynamic"] else sorted(set(contract_props) - arg_names)
    undeclared = sorted(arg_names - set(contract_props))
    if missing or undeclared:
        findings.append(_finding(
            "SS-R016", skill_md, target, contract["line"],
            f"invocation_contract long options contradict entrypoint argparse "
            f"(missing in script: {missing}, undeclared in contract: {undeclared}); "
            "fix: make --long-option names match the contract",
        ))
    for name in sorted(set(contract_props) & arg_names):
        item = options[name]
        expected_required = name in contract_required
        if item["required"] is not None and item["required"] != expected_required:
            findings.append(_finding(
                "SS-R016", skill_md, target, contract["line"],
                f"option --{name} required mismatch: script required={item['required']} "
                f"contract required={expected_required}; fix: align required fields",
            ))
        declared_type = (contract_props.get(name) or {}).get("type")
        if item["boolean"] and declared_type not in {None, "boolean"}:
            findings.append(_finding(
                "SS-R016", skill_md, target, contract["line"],
                f"option --{name} is a boolean flag in argparse but contract type={declared_type!r}; "
                "fix: declare type: boolean",
            ))
        if declared_type == "boolean" and item["boolean"] is False:
            findings.append(_finding(
                "SS-R016", skill_md, target, contract["line"],
                f"contract option --{name} is boolean but argparse expects a value; "
                "fix: use action='store_true' or match the declared type",
            ))
    return findings


def _payload_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Call) and _call_name(node.func) == "json.dumps" and node.args:
        first = node.args[0]
        if isinstance(first, ast.Name):
            return first.id
    return None


def _write_payload_names(call: ast.Call) -> set[str]:
    names: set[str] = set()
    name = _call_name(call.func)
    if name in {"json.dump", "json.dumps"}:
        target = _payload_name(call.args[0]) if call.args else None
    elif name == "print":
        target = _payload_name(call.args[0]) if call.args else None
    elif isinstance(call.func, ast.Attribute) and call.func.attr in {"write_text", "write_bytes"}:
        target = _payload_name(call.args[0]) if call.args else None
    elif isinstance(call.func, ast.Attribute) and call.func.attr == "write":
        owner = _call_name(call.func.value)
        if owner in {"sys.stderr", "sys.stdout"}:
            return names
        target = _payload_name(call.args[0]) if call.args else None
    elif isinstance(call.func, ast.Attribute) and call.func.attr == "writelines":
        target = None
    elif name in {"open", "io.open"} or (
        isinstance(call.func, ast.Attribute) and call.func.attr == "open"
    ):
        target = None
    else:
        target = None
    if target:
        names.add(target)
    return names


def _check_large_stdout(path: Path, target: Path, tree) -> list[Finding]:
    findings = []
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        scoped = list(_scope_nodes(function))
        write_payload: set[str] = set()
        file_writes = False
        for node in scoped:
            if not isinstance(node, ast.Call):
                continue
            if _is_write_call(node) or _call_name(node.func) == "json.dump":
                if _call_name(node.func) in {"print", "sys.stdout.write", "sys.stderr.write"}:
                    continue
                file_writes = True
                write_payload |= _write_payload_names(node)
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "write":
                owner = _call_name(node.func.value)
                if owner not in {"sys.stderr", "sys.stdout"}:
                    file_writes = True
                    write_payload |= _write_payload_names(node)
        if not file_writes or not write_payload:
            continue
        for node in scoped:
            if not isinstance(node, ast.Call):
                continue
            stdout_target = None
            if _call_name(node.func) == "print":
                file_keyword = next((kw for kw in node.keywords if kw.arg == "file"), None)
                if file_keyword is None or _call_name(file_keyword.value) == "sys.stdout":
                    stdout_target = _payload_name(node.args[0]) if node.args else None
            elif _call_name(node.func) == "sys.stdout.write" and node.args:
                stdout_target = _payload_name(node.args[0])
            if stdout_target and stdout_target in write_payload:
                findings.append(_finding(
                    "SS-R017", path, target, node.lineno,
                    "large result is written to a file and printed fully to stdout; "
                    "fix: print a bounded summary and keep the full file as an attachment",
                    severity="warning",
                ))
    return findings


def _output_var_names(function) -> set[str]:
    names: set[str] = set()
    if function is None:
        return names
    assignments: list[tuple[list[ast.Name], ast.AST]] = []
    for node in _scope_nodes(function):
        if isinstance(node, ast.Assign):
            targets = [target for target in node.targets if isinstance(target, ast.Name)]
            assignments.append((targets, node.value))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            assignments.append(([node.target], node.value))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if isinstance(item.optional_vars, ast.Name):
                    assignments.append(([item.optional_vars], item.context_expr))
    changed = True
    while changed:
        changed = False
        for targets, value in assignments:
            if not _output_dir_reference(names, value):
                continue
            for target in targets:
                if target.id not in names:
                    names.add(target.id)
                    changed = True
    return names


def _output_dir_reference(names: set[str], node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in names:
            return True
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            if "SKILL_OUTPUT_DIR" in child.value:
                return True
    return False


def _module_output_var_names(tree) -> set[str]:
    names: set[str] = set()
    changed = True
    assignments: list[tuple[list[ast.Name], ast.AST]] = []
    for node in _scope_nodes(tree):
        if isinstance(node, ast.Assign):
            targets = [t for t in node.targets if isinstance(t, ast.Name)]
            assignments.append((targets, node.value))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            assignments.append(([node.target], node.value))
    while changed:
        changed = False
        for targets, value in assignments:
            if not _output_dir_reference(names, value):
                continue
            for target in targets:
                if target.id not in names:
                    names.add(target.id)
                    changed = True
    return names


def _data_dir_reference(data_vars: set[str], node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in data_vars:
            return True
        if (
            isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and "SKILL_DATA_DIR" in child.value
        ):
            return True
    return False


def _data_var_names(tree) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if any(
                isinstance(child, ast.Constant)
                and isinstance(child.value, str)
                and "SKILL_DATA_DIR" in child.value
                for child in ast.walk(node.value)
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
            and any(
                isinstance(child, ast.Constant)
                and isinstance(child.value, str)
                and "SKILL_DATA_DIR" in child.value
                for child in ast.walk(node.value)
            )
        ):
            names.add(node.target.id)
    return names


def _model_data_scope(source: str, function, data_vars: set[str] | None = None) -> bool:
    if function is None:
        return "SKILL_DATA_DIR" in (source or "")
    data_vars = data_vars or set()
    for child in _scope_nodes(function):
        if isinstance(child, ast.Name) and child.id in data_vars:
            return True
        if (
            isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and "SKILL_DATA_DIR" in child.value
        ):
            return True
    return False


def _has_protection_markers(source: str, function) -> bool:
    if function is None:
        return False
    for node in _scope_nodes(function):
        if isinstance(node, ast.Call):
            name = _call_name(node.func)
            if name in {"os.replace", "os.rename", "fcntl.flock", "fcntl.lockf", "os.open"}:
                if name != "os.open" or "O_EXCL" in _string_constants(node):
                    return True
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"replace", "rename"}:
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "os":
                    return True
            if isinstance(node.func, ast.Attribute) and node.func.attr in {
                "lock", "acquire", "flock",
            }:
                return True
            if _call_name(node.func).endswith(("Lock", "Semaphore")):
                return True
        if isinstance(node, ast.Attribute) and re.search(
            r"revision|version|lock", node.attr, re.IGNORECASE
        ):
            return True
        if isinstance(node, ast.Name) and re.search(
            r"revision|version|lock", node.id, re.IGNORECASE
        ):
            return True
    return False


def _is_read_call(node: ast.Call) -> bool:
    name = _call_name(node.func)
    if name in {"open", "io.open"} or (
        isinstance(node.func, ast.Attribute) and node.func.attr == "open"
    ):
        return not _is_write_call(node)
    return isinstance(node.func, ast.Attribute) and node.func.attr in {"read_text", "read_bytes"}


def _write_target(call: ast.Call) -> ast.AST | None:
    if isinstance(call.func, ast.Attribute) and call.func.attr in {"write_text", "write_bytes"}:
        return call.func.value
    if _call_name(call.func) in {"open", "io.open"} or (
        isinstance(call.func, ast.Attribute) and call.func.attr == "open"
    ):
        if call.args:
            return call.args[0]
        return next((kw.value for kw in call.keywords if kw.arg == "file"), None)
    return None


def _is_append_only_open(call: ast.Call) -> bool:
    if not (
        _call_name(call.func) in {"open", "io.open"}
        or (isinstance(call.func, ast.Attribute) and call.func.attr == "open")
    ):
        return False
    mode = _open_mode(call)
    return "a" in mode and not any(flag in mode for flag in "wx+")


def _check_shared_state(path: Path, target: Path, source: str, tree) -> list[Finding]:
    findings = []
    parents = _index_parents(tree)
    data_vars = _data_var_names(tree)
    module_output_names = _module_output_var_names(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_write_call(node):
            continue
        if _is_append_only_open(node):
            continue
        function = _enclosing_function(node, parents)
        if not _model_data_scope(source, function, data_vars):
            continue
        if _has_protection_markers(source, function):
            continue
        # Ordinary deliverables under SKILL_OUTPUT_DIR are not shared state.
        output_names = module_output_names | (_output_var_names(function) if function else set())
        target_expr = _write_target(node)
        if target_expr is not None and _output_dir_reference(output_names, target_expr):
            continue
        line_text = source.splitlines()[node.lineno - 1] if node.lineno <= len(source.splitlines()) else ""
        if "SKILL_OUTPUT_DIR" in line_text:
            continue
        reads_in_scope = any(
            isinstance(child, ast.Call) and _is_read_call(child)
            for child in _scope_nodes(function) if function is not None
        )
        reason = (
            "read-modify-write of shared SKILL_DATA_DIR state has no visible concurrency protection"
            if reads_in_scope
            else "direct overwrite of shared SKILL_DATA_DIR state is not atomic"
        )
        findings.append(_finding(
            "SS-R018", path, target, node.lineno,
            f"{reason}; fix: write a temp file + os.replace and use revision/CAS or a lock",
            severity="warning",
        ))
    return findings


_TEMP_PATH_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:temp|tmp|cache|staging)(?:[^a-z0-9]|$)|\.(?:part|tmp)(?:$|[^a-z0-9])"
)


def _pathish_markers(node: ast.AST) -> str:
    parts: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            parts.append(child.id)
        elif isinstance(child, ast.Constant) and isinstance(child.value, str):
            parts.append(child.value)
    return " ".join(parts).lower()


def _copy_destination(node: ast.Call) -> ast.AST | None:
    if len(node.args) >= 2:
        return node.args[1]
    for keyword in node.keywords:
        if keyword.arg in {"dst", "dest"}:
            return keyword.value
    return None


def _copy_source(node: ast.Call) -> ast.AST | None:
    return node.args[0] if node.args else None


def _looks_temporary(node: ast.AST | None) -> bool:
    if node is None:
        return False
    return bool(_TEMP_PATH_RE.search(_pathish_markers(node)))


def _file_suffixes(node: ast.AST | None) -> set[str]:
    if node is None:
        return set()
    return {
        Path(child.value).suffix.lower()
        for child in ast.walk(node)
        if isinstance(child, ast.Constant)
        and isinstance(child.value, str)
        and Path(child.value).suffix
    }


def _check_redundant_move(path: Path, target: Path, source: str, tree) -> list[Finding]:
    findings = []
    parents = _index_parents(tree)
    copy_calls = {
        "shutil.copy", "shutil.copy2", "shutil.copyfile", "shutil.move",
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node.func)
        if name in copy_calls:
            dest = _copy_destination(node)
            if dest is None:
                continue
            src = _copy_source(node)
            if _looks_temporary(src):
                continue
            source_suffixes = _file_suffixes(src)
            dest_suffixes = _file_suffixes(dest)
            if source_suffixes and dest_suffixes and source_suffixes.isdisjoint(dest_suffixes):
                continue  # intentional format conversion / packaging
            function = _enclosing_function(node, parents)
            output_names = _module_output_var_names(tree) | (
                _output_var_names(function) if function else set()
            )
            if _output_dir_reference(output_names, dest):
                findings.append(_finding(
                    "SS-R020", path, target, node.lineno,
                    f"{name} copies a file into the output directory; "
                    "fix: generate the final deliverable directly in SKILL_OUTPUT_DIR "
                    "(ignore intentional format conversion/cache copies)",
                    severity="warning",
                ))
        elif _is_write_call(node):
            if _is_append_only_open(node):
                continue
            function = _enclosing_function(node, parents)
            if function is None:
                continue
            scoped = list(_scope_nodes(function))
            filename = next(
                (
                    item.value for item in ast.walk(node)
                    if isinstance(item, ast.Constant)
                    and isinstance(item.value, str)
                    and item.value.endswith((".json", ".md", ".html", ".csv", ".txt", ".pdf", ".xlsx"))
                ),
                None,
            )
            if not filename:
                continue
            target_expr = _write_target(node)
            if _looks_temporary(target_expr) or _data_dir_reference(_data_var_names(tree), target_expr):
                continue
            output_names = _output_var_names(function)
            if _output_dir_reference(output_names, target_expr):
                continue
            for other in scoped:
                if other is node or not isinstance(other, ast.Call) or not _is_write_call(other):
                    continue
                if not any(
                    isinstance(item, ast.Constant) and item.value == filename
                    for item in ast.walk(other)
                ):
                    continue
                other_target = _write_target(other)
                if other_target is not None and _output_dir_reference(output_names, other_target):
                    findings.append(_finding(
                        "SS-R020", path, target, node.lineno,
                        f"same final filename {filename!r} is written outside and inside "
                        "the output directory; "
                        "fix: generate the final deliverable directly in SKILL_OUTPUT_DIR",
                        severity="warning",
                    ))
                    break
    return findings



def _check_instruction_size(target: Path) -> list[Finding]:
    path = target / "SKILL.md"
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size < INSTRUCTION_WARN_BYTES:
        return []
    return [_finding(
        "SS-R019", path, target, 1,
        f"SKILL.md is {size} bytes (warning line {INSTRUCTION_WARN_BYTES}); "
        "fix: split detailed guidance into references/ (import hard limit stays unchanged)",
        severity="warning",
    )]


def _check_python(path: Path, target: Path, source: str, tree, expected_name) -> list[Finding]:
    parents = _index_parents(tree)
    findings = []
    findings += _check_direct_http(path, target, tree)
    findings += _check_manual_headers(path, target, tree)
    findings += _check_subprocess_requests(path, target, tree)
    findings += _check_fail_loud(path, target, tree)
    findings += _check_fail_envelope(path, target, tree)
    findings += _check_large_stdout(path, target, tree)
    findings += _check_shared_state(path, target, source, tree)
    findings += _check_redundant_move(path, target, source, tree)
    findings += _check_output_dir(path, target, source, tree, parents)
    findings += _check_session_manager(path, target, tree, expected_name)
    return findings


# --------------------------------------------------------------------------- #
# text checks and report
# --------------------------------------------------------------------------- #

def _check_internal_urls(target: Path, files) -> list[Finding]:
    findings = []
    for path in files:
        if path.suffix.lower() not in TEXT_SUFFIXES or path.is_symlink():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for number, line in enumerate(lines, 1):
            if INTERNAL_URL_RE.search(line):
                findings.append(_finding("SS-R012", path, target, number, "hard-coded internal URL"))
    return findings


def _deduplicate(findings: list[Finding]) -> list[Finding]:
    seen = set()
    unique = []
    for finding in sorted(findings, key=lambda item: (item.file, item.line, item.rule, item.message)):
        key = (finding.rule, finding.file, finding.line, finding.message)
        if key not in seen:
            seen.add(key)
            unique.append(finding)
    return unique


def check_skill(target: Path) -> list[Finding]:
    files = _iter_files(target)
    findings = _check_file_types(target, files)
    manifest = _load_manifest(target, findings)
    executable = (isinstance(manifest, dict) and "entrypoint" in manifest) or any(
        path.parent == target / "scripts" and path.suffix.lower() in SCRIPT_SUFFIXES for path in files
    )
    frontmatter, frontmatter_line, contract = _load_frontmatter(target, findings, executable)
    findings += _check_manifest_fields(target, manifest)
    findings += _check_identity(target, manifest, frontmatter, frontmatter_line)
    findings += _check_instruction_size(target)

    parsed = []
    for path in files:
        if path.suffix != ".py":
            continue
        source, tree, errors = _parse_python(path, target)
        findings += errors
        if tree is not None:
            parsed.append((path, source, tree))
    expected_name = None
    if isinstance(manifest, dict) and isinstance(manifest.get("name"), str):
        expected_name = manifest["name"]
    elif isinstance(frontmatter, str):
        expected_name = frontmatter
    findings += _check_platform_usage(target, manifest, parsed)
    findings += _check_invocation_contract(target, contract, parsed, manifest, files)
    for path, source, tree in parsed:
        findings += _check_python(path, target, source, tree, expected_name)
    findings += _check_internal_urls(target, files)
    return _deduplicate(findings)


def _target_fingerprint(target: Path, files) -> str:
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda item: item.relative_to(target).as_posix()):
        relative = path.relative_to(target).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"<unreadable>")
        digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def _summary(findings: list[Finding], file_count: int) -> dict:
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = sum(1 for item in findings if item.severity == "warning")
    return {"errors": errors, "warnings": warnings, "files": file_count}


def _render_json(target: Path, findings: list[Finding]) -> str:
    files = _iter_files(target)
    summary = _summary(findings, len(files))
    summary["fingerprint"] = _target_fingerprint(target, files)
    payload = {
        "target": str(target),
        "summary": summary,
        "findings": [asdict(item) for item in findings],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _render_markdown(target: Path, findings: list[Finding]) -> str:
    files = _iter_files(target)
    summary = _summary(findings, len(files))
    fingerprint = _target_fingerprint(target, files)
    result = "FAIL" if summary["errors"] else "PASS"
    lines = [
        f"# Skill Review: {target.name}",
        "",
        f"- Target: `{target}`",
        f"- Fingerprint: `{fingerprint}`",
        f"- Result: {result}",
        f"- Findings: {summary['errors']} error(s), "
        f"{summary['warnings']} warning(s), {summary['files']} file(s)",
        "",
    ]
    if not findings:
        lines.append("No findings.")
        return "\n".join(lines) + "\n"
    lines.extend([
        "> 规则 ID 仅用于追踪；请优先阅读“问题”和“说明”。",
        "",
        "| 级别 | 问题 | 位置 | 说明 |",
        "|------|------|------|------|",
    ])
    for item in findings:
        message = item.message.replace("|", "\\|")
        title = RULE_TITLES.get(item.rule, "规则问题")
        severity = SEVERITY_LABELS.get(item.severity, item.severity)
        lines.append(
            f"| {severity} | {title}（{item.rule}） | `{item.file}:{item.line}` | {message} |"
        )
    return "\n".join(lines) + "\n"


def _write_report(path: Path, text: str) -> bool:
    env_out = (os.environ.get("SKILL_OUTPUT_DIR") or "").strip()
    if env_out:
        root = os.path.realpath(env_out)
        if os.path.commonpath([root, os.path.realpath(str(path))]) != root:
            sys.stderr.write("self-skill-review: report path must be inside SKILL_OUTPUT_DIR\n")
            return False
    try:
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        sys.stderr.write(f"self-skill-review: cannot write report: {exc}\n")
        return False
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Read-only deterministic Skill review")
    parser.add_argument("--target", required=True, help="Skill directory to review")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--output", default="", help="write the report to this path instead of stdout")
    args = parser.parse_args(argv)

    target = Path(args.target).expanduser()
    if not target.is_dir():
        sys.stderr.write(f"self-skill-review: target directory not found: {target}\n")
        return 2
    target = target.resolve()

    try:
        findings = check_skill(target)
    except OSError as exc:
        sys.stderr.write(f"self-skill-review: cannot read target: {exc}\n")
        return 2

    report = _render_json(target, findings) if args.format == "json" else _render_markdown(target, findings)
    if args.output:
        if not _write_report(Path(args.output), report):
            return 2
    else:
        sys.stdout.write(report)

    errors = sum(1 for item in findings if item.severity == "error")
    warnings = len(findings) - errors
    if errors:
        sys.stderr.write(f"self-skill-review: {errors} error(s), {warnings} warning(s)\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
