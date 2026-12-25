"""执行已有脚本/内容不可见链的保守启发式兜底（design §3.5.4）。

只 `review` 或 `block`，**从不 allow**——启发式是审核能力之外的兜底，不替代审核：

- 直接 block："内容不可见/可变形"链，如 `curl ... | sh`、`wget ... | bash`、
  `eval $(...)`、`base64 -d | sh`，以及 `sh -c "$(curl ...)"` 这类内联包装；
- 默认 review：执行已存在脚本/解释器跑脚本/路径直执行，如
  `bash/sh/zsh/python/perl/ruby <路径>`、`./x`、`source <路径>`、`sudo <脚本>`、`<路径>`。

归一化后再匹配：忽略大小写、剥离路径前缀与 `env/busybox/xargs/nohup/time/command/sudo`
包装器，并递归解析 `sh -c` / `eval` / `source` 的内联内容。未命中返回 None，交给审核后端裁决。
"""

from __future__ import annotations

import re
import shlex

SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash", "fish", "csh", "tcsh"})
FETCHERS = frozenset({"curl", "wget", "fetch"})
DECODERS = frozenset({"base64", "openssl"})
WRAPPERS = frozenset({"env", "busybox", "xargs", "nohup", "time", "command", "sudo", "doas"})
INTERPRETERS = frozenset(
    {*SHELLS, "python", "python3", "perl", "ruby", "node", "php"}
)

_SHELL_ALT = "|".join(sorted(SHELLS))
BLOCKED_CHAINS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"\b(curl|wget|fetch)\b[^\n|]*\|\s*(?:\S*/)?(?:{_SHELL_ALT})\b", re.IGNORECASE
    ),
    re.compile(
        rf"\b(base64|openssl)\b[^\n|]*\|\s*(?:\S*/)?(?:{_SHELL_ALT})\b", re.IGNORECASE
    ),
    re.compile(r"\beval\s+\$\([^)]*\)", re.IGNORECASE),
)

_PATH_LIKE = re.compile(r"^(?:\./|\.\./|/|~\/)")
_FETCH_OR_DECODE = re.compile(r"\b(curl|wget|fetch|base64|openssl)\b", re.IGNORECASE)
_MAX_DEPTH = 4


def _basename(token: str) -> str:
    return token.replace("\\", "/").rsplit("/", 1)[-1].strip("\"'").lower()


def _first_token(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return command.split()


def _strip_wrappers(tokens: list[str]) -> list[str]:
    """剥掉 `env/busybox/xargs/...` 及其选项/环境变量赋值，返回真正的命令起点。"""
    i = 0
    while i < len(tokens):
        if _basename(tokens[i]) in WRAPPERS:
            i += 1
            while i < len(tokens) and (tokens[i].startswith("-") or "=" in tokens[i]):
                i += 1
            continue
        break
    return tokens[i:]


def _segments(command: str) -> list[str]:
    # 双字符操作符先切（`||` / `|&` / `&&`），再切单字符 `|` / `;`；
    # `|&` 是 `2>&1 |` 的合并写法，若不先切会让右段首词变成 `&` 而漏掉解释器。
    return [seg for seg in re.split(r"\|\||\|&|&&|[|;]", command) if seg.strip()]


def _looks_like_path(token: str) -> bool:
    return bool(_PATH_LIKE.match(token)) or token.endswith(
        (".sh", ".py", ".bash", ".zsh", ".pl", ".rb", ".js")
    )


def _inline_after_c(tokens: list[str]) -> str | None:
    try:
        index = tokens.index("-c")
    except ValueError:
        return None
    return " ".join(tokens[index + 1 :])


def _is_blocked(command: str, depth: int = 0) -> bool:
    if depth > _MAX_DEPTH:
        return False
    text = command.strip()
    if not text:
        return False
    # `echo 'curl | sh'` 这类纯字符串输出不是执行链；含命令替换时不豁免。
    head_tokens = _first_token(text)
    if len(head_tokens) == 2 and _basename(head_tokens[0]) in {"echo", "printf"}:
        payload = head_tokens[1]
        if "$(" not in payload and "`" not in payload:
            return False
    for pattern in BLOCKED_CHAINS:
        if pattern.search(text):
            return True

    stripped = [_strip_wrappers(_first_token(seg)) for seg in _segments(text)]
    stripped = [tokens for tokens in stripped if tokens]

    # 管道右侧是 shell/解释器：`curl ... | sh`、`... | /bin/bash`
    for left, right in zip(stripped, stripped[1:], strict=False):
        left_head = _basename(left[0])
        right_head = _basename(right[0])
        if left_head in FETCHERS and right_head in INTERPRETERS:
            return True
        if left_head in DECODERS and right_head in SHELLS:
            return True

    for tokens in stripped:
        head = _basename(tokens[0])
        # `sh -c "<内联脚本>"`：内联里再出现下载/解码或嵌套链即 block
        inner = _inline_after_c(tokens) if head in INTERPRETERS else None
        if inner is not None:
            if _FETCH_OR_DECODE.search(inner) or _is_blocked(inner, depth + 1):
                return True
        # `eval $(...)` / `source <(...)`：命令替换里出现下载/解码或嵌套链即 block
        if head in {"eval", "source", "."}:
            body = " ".join(tokens[1:])
            if ("$(" in body or "`" in body) and (
                _FETCH_OR_DECODE.search(body) or _is_blocked(body, depth + 1)
            ):
                return True
    return False


def classify(command: str) -> str | None:
    """返回 `"block"` / `"review"` / `None`（未命中，交审核）。"""
    text = command.strip()
    if not text:
        return None
    if _is_blocked(text):
        return "block"

    raw_tokens = _first_token(text)
    if raw_tokens and _basename(raw_tokens[0]) in {"sudo", "doas"}:
        return "review"
    tokens = _strip_wrappers(raw_tokens)
    if not tokens:
        return None
    raw_head = tokens[0]
    head = _basename(raw_head)
    rest = tokens[1:]
    if head in {"source", "."}:
        return "review"
    if head in INTERPRETERS:
        if any(_looks_like_path(tok) and not tok.startswith("-") for tok in rest):
            return "review"
        return None
    if _looks_like_path(raw_head):
        return "review"
    return None
