from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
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
_ESCAPED_JSON_KEY = re.compile(r'(?P<quote>\\+")(?P<key>[\w.:-]+)(?P=quote)\s*:\s*')
_ESCAPED_QUOTE = re.compile(r'\\+"')
_UNESCAPED_QUOTE = re.compile(r'(?<!\\)"')
_MAX_JSON_REDACTION_DEPTH = 32


@dataclass(frozen=True, slots=True)
class _JsonPairs:
    pairs: tuple[tuple[str, Any], ...]


def _json_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any] | _JsonPairs:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            return _JsonPairs(tuple(pairs))
        result[key] = value
    return result


def _dump_json_value(value: Any) -> str:
    if isinstance(value, _JsonPairs):
        return "{" + ", ".join(
            f"{json.dumps(key, ensure_ascii=False)}: {_dump_json_value(item)}"
            for key, item in value.pairs
        ) + "}"
    if isinstance(value, dict):
        return "{" + ", ".join(
            f"{json.dumps(key, ensure_ascii=False)}: {_dump_json_value(item)}"
            for key, item in value.items()
        ) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_dump_json_value(item) for item in value) + "]"
    return json.dumps(value, ensure_ascii=False)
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


def _mask_json_value_literal(value: str) -> str:
    if value[:1] in {'"', "'"}:
        quote = value[0]
        return f"{quote}***{quote}"
    return '"***"'


def _redact_json_data(value: Any, depth: int) -> Any:
    if isinstance(value, _JsonPairs):
        return _JsonPairs(tuple(
            (
                key,
                REDACTED
                if is_sensitive_key(str(key))
                else _redact_json_data(item, depth),
            )
            for key, item in value.pairs
        ))
    if isinstance(value, dict):
        return {
            key: (
                REDACTED
                if is_sensitive_key(str(key))
                else _redact_json_data(item, depth)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_json_data(item, depth) for item in value]
    if isinstance(value, str):
        return _redact_text_layers(value, depth + 1)
    return value


def _redact_json_text(value: str, depth: int) -> str | None:
    if not value.lstrip().startswith(("{", "[", '"')):
        return None
    try:
        parsed = json.loads(value, object_pairs_hook=_json_object_pairs)
    except (TypeError, ValueError):
        # JSON lines may include escaped key names that plain-text matching cannot decode.
        if "\n" in value and value.lstrip().startswith("{"):
            lines = value.split("\n")
            if all(not line.strip() or line.strip().startswith("{") and line.strip().endswith("}")
                   for line in lines):
                return "\n".join(_redact_text_layers(line, depth + 1) for line in lines)
        return None
    redacted = _redact_json_data(parsed, depth)
    if redacted == parsed:
        return value
    try:
        return json.dumps(redacted, ensure_ascii=False)
    except TypeError:
        return _dump_json_value(redacted)
    except ValueError:
        return REDACTED


def _redact_text_layers(value: str, depth: int) -> str:
    if depth <= _MAX_JSON_REDACTION_DEPTH:
        if (structured := _redact_json_text(value, depth)) is not None:
            return structured
        if _ESCAPED_JSON_KEY.search(value):
            try:
                decoded = json.loads('"' + value + '"')
            except (TypeError, ValueError):
                decoded = None
            if (
                isinstance(decoded, str)
                and (
                    json.dumps(decoded, ensure_ascii=False)[1:-1] == value
                    or json.dumps(decoded)[1:-1] == value
                )
            ):
                try:
                    json.loads(decoded)
                except (TypeError, ValueError):
                    pass
                else:
                    redacted_decoded = _redact_text_layers(decoded, depth + 1)
                    if redacted_decoded == decoded:
                        return value
                    return json.dumps(redacted_decoded, ensure_ascii=False)[1:-1]
            if not _UNESCAPED_QUOTE.search(value):
                decoded = value.replace('\\"', '"')
                redacted = _redact_text_layers(decoded, depth + 1)
                if redacted == decoded:
                    return value
                return redacted.replace('"', '\\"')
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


def _escaped_quote_matches(token: str, candidate: str) -> bool:
    base = len(token) - 1
    run = len(candidate) - 1
    if base <= 0 or run < base:
        return False
    return (run - base) % (base + 1) == 0


def _escaped_string_close(text: str, start: int, token: str) -> int | None:
    for close in _ESCAPED_QUOTE.finditer(text, start):
        if _escaped_quote_matches(token, close.group(0)):
            return close.end()
    return None


def _json_container_end(text: str, start: int) -> int:
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    quote_char: str | None = None
    index = start
    while index < len(text):
        char = text[index]
        if quote_char is not None:
            if char == "\\":
                index += 2
                continue
            if char == quote_char:
                quote_char = None
        elif char in {'"', "'"}:
            quote_char = char
        elif char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return len(text)


def _escaped_container_end(text: str, start: int) -> int:
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    quote_token: str | None = None
    index = start
    while index < len(text):
        if quote_token is not None:
            match = _ESCAPED_QUOTE.search(text, index)
            if match is None:
                return len(text)
            if _escaped_quote_matches(quote_token, match.group(0)):
                quote_token = None
            index = match.end()
            continue
        match = _ESCAPED_QUOTE.match(text, index)
        if match is not None:
            quote_token = match.group(0)
            index = match.end()
            continue
        char = text[index]
        if char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return len(text)


def _mask_json_fields(text: str) -> str:
    """stderr 可能含前缀、多个 JSON 或半个值，逐键处理，不要求整段可解析。"""
    pieces: list[str] = []
    cursor = 0
    for key in _JSON_KEY.finditer(text):
        if key.start() < cursor or not is_sensitive_key(key["key"]):
            continue
        start = key.end()
        pieces.append(text[cursor:start])
        if start < len(text) and text[start] in "{[":
            end = _json_container_end(text, start)
            pieces.append('"***"')
            cursor = end
            continue
        value = _JSON_VALUE.match(text, start)
        if value is None:
            pieces.append('"***"')
            return "".join(pieces)
        pieces.append(_mask_json_value_literal(value[0]))
        cursor = value.end()
    if not pieces:
        return text
    pieces.append(text[cursor:])
    return "".join(pieces)


def _escaped_json_value_span(
    text: str, start: int, quote_prefix: str
) -> tuple[int, int, str] | None:
    if start >= len(text):
        return None
    quote = _ESCAPED_QUOTE.match(text, start)
    if quote is not None:
        token = quote.group(0)
        close_end = _escaped_string_close(text, quote.end(), token)
        return start, close_end if close_end is not None else len(text), f"{token}***{token}"
    if text[start] in "{[":
        return (
            start,
            _escaped_container_end(text, start),
            f"{quote_prefix}***{quote_prefix}",
        )
    end = start
    while end < len(text) and text[end] not in ",}]\n\r":
        end += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    if end == start:
        return None
    return start, end, f"{quote_prefix}***{quote_prefix}"


def _mask_escaped_json_fields(text: str) -> str:
    """Nested JSON strings in exports/logs escape quotes; mask only that value span."""
    pieces: list[str] = []
    cursor = 0
    for key in _ESCAPED_JSON_KEY.finditer(text):
        if key.start() < cursor or not is_sensitive_key(key["key"]):
            continue
        span = _escaped_json_value_span(text, key.end(), key["quote"])
        if span is None:
            continue
        start, end, replacement = span
        pieces.append(text[cursor:start])
        pieces.append(replacement)
        cursor = end
    if not pieces:
        return text
    pieces.append(text[cursor:])
    return "".join(pieces)


def redact_text(value: str) -> str:
    try:
        return _redact_text_layers(value, 0)
    except RecursionError:
        # Over-deep JSON is untrusted. Keep the execution running without emitting its raw diagnostic.
        return REDACTED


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
