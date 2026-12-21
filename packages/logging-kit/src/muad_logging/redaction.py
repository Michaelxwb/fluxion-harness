from __future__ import annotations

import logging
import re
from typing import Any

from .extras import extra_fields

REDACTED = "***"

#: 敏感键名。**末尾那个裸 `token` 是有意加的**（2026-10-03）：签名取件直链把令牌放在 URL 的
#: `?token=…` 里（TASK-008 的产物取件），而访问日志/代理/浏览器历史都会原样带上整个 URL。
#: 只覆盖 `access_token`/`refresh_token`/`id_token` 这类**限定名**等于给"换个参数名就漏"留门。
#:
#: CHAT 两枚独立 Cookie（`muad_chat_session`/`muad_chat_csrf`，TASK-041）按**名字**入清单：
#: `Cookie: muad_chat_session=…; muad_chat_csrf=…` 里 `cookie` 这个前缀键只吃掉第一对，第二对
#: 不在任何前缀键之下（2026-10-18 TASK-045 canary 反查：第二对曾原文照落日志）。
_SENSITIVE_KEY = (
    r"authorization|proxy-authorization|cookie|set-cookie|api[_-]?key|apikey"
    r"|access[_-]?token|refresh[_-]?token|id[_-]?token|secret|password|passwd"
    r"|credential|private[_-]?key|token|muad[_-]?chat[_-]?session|muad[_-]?chat[_-]?csrf"
    r"|session[_-]?token|client[_-]?secret|bot[_-]?secret|mcp[_-]?secret"
    r"|dsn|database_url"
)
_SENSITIVE_KEY_PATTERN = re.compile(_SENSITIVE_KEY, re.IGNORECASE)
_DIAGNOSTIC_TOKEN_KEYS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "max_tokens",
        "token_coverage",
        "history_budget_tokens",
    }
)
_VALUE_PATTERN = (
    r'"(?:\\.|[^"\\])*(?:"|\\?\Z)|'
    r"'(?:\\.|[^'\\])*(?:'|\\?\Z)|"
    r"""[^\s,;&'"]+"""
)
_KEY_VALUE_PATTERN = re.compile(
    rf"(?P<key>{_SENSITIVE_KEY})(?P<sep>\s*[:=]\s*)(?P<value>{_VALUE_PATTERN})",
    re.IGNORECASE,
)
_JSON_KEY = re.compile(r"""(?P<quote>["'])(?P<key>[\w.:-]+)(?P=quote)\s*:\s*""")
_JSON_VALUE = re.compile(_VALUE_PATTERN)
_AUTH_SCHEME_PATTERN = re.compile(r"\b(?P<scheme>bearer|basic)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_AUTH_HEADER_PATTERN = re.compile(
    r"(?P<key>\b(?:proxy-)?authorization)(?P<sep>\s*:\s*)"
    r"(?P<value>(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+|[^\s,;]+)",
    re.IGNORECASE,
)
_COOKIE_HEADER_PATTERN = re.compile(
    r"(?i)(?<![a-z0-9_-])(?P<prefix>cookie\s*:\s*)(?P<value>[^\r\n]+)"
)
_SET_COOKIE_PATTERN = re.compile(
    r"(?i)(?<![a-z0-9_-])(?P<prefix>set-cookie\s*:\s*)"
    r"(?P<name>[^=;\s]+)=(?P<value>[^;]*)"
)
_PEM_PRIVATE_KEY_PATTERN = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)


def is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _DIAGNOSTIC_TOKEN_KEYS:
        return False
    return bool(_SENSITIVE_KEY_PATTERN.search(lowered))


def _mask_value_literal(value: str) -> str:
    if len(value) >= 2 and value[0] in {'"', "'"} and value[-1] == value[0]:
        return f"{value[0]}***{value[0]}"
    return "***"


def _mask_cookie_header(match: re.Match[str]) -> str:
    prefix = match.group("prefix")
    parts: list[str] = []
    for part in match.group("value").split(";"):
        if "=" in part:
            name, _sep, _value = part.partition("=")
            leading = name[: len(name) - len(name.lstrip())]
            parts.append(f"{leading}{name.strip()}=***")
        elif part.strip():
            parts.append("***")
        else:
            parts.append(part)
    return prefix + ";".join(parts)


def _mask_json_fields(text: str) -> str:
    """stderr 可能含前缀、多个 JSON 或半个值，逐键处理，不要求整段可解析。"""
    pieces: list[str] = []
    cursor = 0
    for key in _JSON_KEY.finditer(text):
        if key.start() < cursor or not is_sensitive_key(key["key"]):
            continue
        start = key.end()
        pieces.append(text[cursor:start])
        # 复合凭据或损坏的值无法可靠确定边界，保守遮住余下内容。
        value = _JSON_VALUE.match(text, start)
        if value is None or text[start] in "{[":
            pieces.append(REDACTED)
            return "".join(pieces)
        pieces.append(_mask_value_literal(value[0]))
        cursor = value.end()
    if not pieces:
        return text
    pieces.append(text[cursor:])
    return "".join(pieces)


def _mask_escaped_json_fields(text: str) -> str:
    """Nested JSON strings in exports/logs escape quotes; mask those keys too."""
    key_pattern = re.compile(r'(?P<quote>\\+")(?P<key>[\w.:-]+)(?P=quote)\s*:\s*')
    value_pattern = re.compile(r'\\+"(?:\\.|[^"\\])*\\+"')
    pieces: list[str] = []
    cursor = 0
    for key in key_pattern.finditer(text):
        if key.start() < cursor or not is_sensitive_key(key["key"]):
            continue
        value = value_pattern.match(text, key.end())
        if value is None:
            continue
        pieces.append(text[cursor:value.start()])
        pieces.append('\\"***\\"')
        cursor = value.end()
    if not pieces:
        return text
    pieces.append(text[cursor:])
    return "".join(pieces)


def redact_text(value: str) -> str:
    value = _PEM_PRIVATE_KEY_PATTERN.sub("***", value)
    value = _mask_escaped_json_fields(value)
    value = _mask_json_fields(value)
    value = _COOKIE_HEADER_PATTERN.sub(_mask_cookie_header, value)
    value = _SET_COOKIE_PATTERN.sub(
        lambda match: f"{match.group('prefix')}{match.group('name')}=***", value
    )
    value = _AUTH_HEADER_PATTERN.sub(
        lambda match: f"{match.group('key')}{match.group('sep')}***", value
    )
    value = _AUTH_SCHEME_PATTERN.sub(lambda match: f"{match.group('scheme')} {REDACTED}", value)
    return _KEY_VALUE_PATTERN.sub(
        lambda match: (
            f"{match.group('key')}{match.group('sep')}"
            f"{_mask_value_literal(match.group('value'))}"
        ),
        value,
    )


def redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: REDACTED if is_sensitive_key(str(key)) else redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    if isinstance(value, str):
        return redact_text(value)
    return value


class RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = redact_text(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        # `extra={...}` 的每个键都被标准库挂成了 record 属性 —— 这里**必须**一并脱敏。
        # 它与 formatter 是同一个通道的两半：只修 formatter 那一半，等于把未脱敏的字段
        # 直接写进日志文件（2026-10-03 review）。
        for key, value in extra_fields(record).items():
            record.__dict__[key] = (
                REDACTED if is_sensitive_key(key) else redact_value(value)
            )
        return True
