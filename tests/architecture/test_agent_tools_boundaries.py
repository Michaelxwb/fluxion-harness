"""The shared tool package must stay free of host and IO dependencies."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "packages/agent-tools/src"
APP_MODULES = frozenset(
    (
        "muad_agent_runtime",
        "muad_agent_worker",
        "muad_im_gateway",
        "muad_im_connector",
        "muad_console_platform",
    )
)
IO_MODULES = frozenset(
    ("sqlalchemy", "alembic", "asyncpg", "psycopg", "redis", "httpx", "fastapi", "uvicorn")
)


def _imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".", 1)[0])
    return roots


def test_agent_tools_does_not_import_host_or_io_modules() -> None:
    paths = sorted(TOOLS.rglob("*.py"))
    assert paths, "agent-tools package is missing"
    for path in paths:
        overlap = _imported_roots(path) & (APP_MODULES | IO_MODULES)
        assert not overlap, f"{path.relative_to(ROOT)} imports {sorted(overlap)}"


def test_agent_tools_has_no_python_module_level_settings_access() -> None:
    for path in sorted(TOOLS.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "process_settings" not in text, f"{path.relative_to(ROOT)} reads process settings"
