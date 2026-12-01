"""执行已有脚本/内容不可见链的保守启发式兜底（design §3.5.4）。

只 `review` 或 `block`，**从不 allow**——启发式是审核能力之外的兜底，不替代审核：

- 直接 block："内容不可见/可变形"链，如 `curl ... | sh`、`wget ... | bash`、
  `eval $(...)`、`base64 -d | sh`；
- 默认 review：执行已存在脚本/解释器跑脚本/路径直执行，如
  `bash/sh/zsh/python/perl/ruby <路径>`、`./x`、`source <路径>`、`sudo <脚本>`、`<路径>`。

未命中返回 None，交给审核后端裁决。
"""

from __future__ import annotations

import re
import shlex

BLOCKED_CHAINS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(curl|wget)\b[^\n|]*\|\s*(sh|bash|zsh)\b"),
    re.compile(r"\beval\s+\$\(\s*base64\s+-d", re.IGNORECASE),
    re.compile(r"\bbase64\s+(?:-d|--decode)\b[^\n|]*\|\s*(sh|bash|zsh)\b"),
    re.compile(r"\beval\s+\$\([^)]*\)"),
)

_INTERPRETERS = frozenset({"bash", "sh", "zsh", "python", "python3", "perl", "ruby", "node"})

_PATH_LIKE = re.compile(r"^(?:\./|\.\./|/|~\/)")


def _first_token(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return command.split()


def _looks_like_path(token: str) -> bool:
    return bool(_PATH_LIKE.match(token)) or token.endswith(
        (".sh", ".py", ".bash", ".zsh", ".pl", ".rb", ".js")
    )


def classify(command: str) -> str | None:
    """返回 `"block"` / `"review"` / `None`（未命中，交审核）。"""
    text = command.strip()
    if not text:
        return None
    for pattern in BLOCKED_CHAINS:
        if pattern.search(text):
            return "block"
    tokens = _first_token(text)
    if not tokens:
        return None
    head = tokens[0]
    rest = tokens[1:]
    # sudo <脚本/解释器>
    if head == "sudo":
        return "review"
    # source <路径>
    if head in {"source", "."}:
        return "review"
    # 解释器跑脚本路径：bash <path> / python <path>
    if head in _INTERPRETERS:
        if any(_looks_like_path(tok) and not tok.startswith("-") for tok in rest):
            return "review"
        return None
    # 路径直执行 / ./x
    if _looks_like_path(head):
        return "review"
    return None
