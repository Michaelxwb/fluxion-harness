"""Delivery hot-path helpers stay within the project's single-responsibility size limit."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

MAX_FUNCTION_LINES = 50
TARGETS = {
    "apps/im-connector/src/muad_im_connector/outbound.py": (
        "_arbitrate_receipt",
        "_artifact",
        "_delta",
        "_execute",
        "_handle_entry",
        "_message",
        "_parse_receipt",
        "_run_commands",
        "_status",
        "_terminal",
        "_text",
        "replay_expired",
    ),
    "packages/message-delivery/src/muad_message_delivery/receipts.py": ("judge_response",),
    "scripts/delivery_cutover.py": ("inventory",),
}


def test_delivery_hot_path_functions_stay_within_single_responsibility() -> None:
    offenders: list[str] = []
    for relative, names in TARGETS.items():
        tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
        found: dict[str, int] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
                found[node.name] = node.end_lineno - node.lineno + 1
        for name in names:
            lines = found.get(name)
            if lines is None:
                offenders.append(f"{relative}:{name} missing")
            elif lines > MAX_FUNCTION_LINES:
                offenders.append(f"{relative}:{name} has {lines} lines")
    assert offenders == [], f"functions exceeding {MAX_FUNCTION_LINES} lines: {offenders}"
