#!/usr/bin/env python3
"""Fail when agent-owned user-visible copy is written inline instead of cataloged.

The catalog is ``config/agent-messages.yaml``.  This check covers the two
places that render it: failure hints and finalization templates.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = (
    ROOT / "apps/agent-runtime/src/muad_agent_runtime/application/finalization",
    ROOT / "packages/agent-core/src/muad_agent_core/failures.py",
    ROOT / "packages/agent-core/src/muad_agent_core/messages.py",
)
CJK = re.compile(r"[\u3000-\u303f\u3400-\u9fff\uf900-\ufaff\uff01-\uffef]")


def docstrings(tree: ast.AST) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list) or not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            found.add(id(first.value))
    return found


def violations(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    skipped = docstrings(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "_pick":
                found.append(
                    f"{path.relative_to(ROOT)}:{node.lineno}: _pick is not allowed; "
                    "use config/agent-messages.yaml"
                )
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in skipped
            and CJK.search(node.value)
        ):
            snippet = " ".join(node.value.split())[:80]
            found.append(
                f"{path.relative_to(ROOT)}:{node.lineno}: inline CJK text: {snippet}"
            )
    return found


def main() -> None:
    found: list[str] = []
    for target in TARGETS:
        paths = [target] if target.is_file() else sorted(target.rglob("*.py"))
        for path in paths:
            found.extend(violations(path))
    if found:
        print("\n".join(found))
        raise SystemExit(1)
    print("agent message hardcode check OK")


if __name__ == "__main__":
    main()
