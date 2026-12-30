"""The shared tool package must stay free of host and IO dependencies."""

from __future__ import annotations

import ast
import tomllib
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


PARSER_IMPORTS = frozenset(("pypdf", "docx", "openpyxl", "pptx"))
PARSER_PACKAGES = ("pypdf", "python-docx", "openpyxl", "python-pptx")


def _top_level_imports(tree: ast.AST) -> set[str]:
    roots: set[str] = set()

    def walk(node: ast.AST, in_function: bool) -> None:
        inside = in_function or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        if not inside and isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif not inside and isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".", 1)[0])
        for child in ast.iter_child_nodes(node):
            walk(child, inside)

    walk(tree, False)
    return roots


def _dependency_names(path: Path) -> set[str]:
    project = tomllib.loads(path.read_text(encoding="utf-8"))["project"]
    return {str(item).split(">=", 1)[0].split("<", 1)[0] for item in project["dependencies"]}


def test_attachment_parser_dependencies_have_one_source_and_no_top_level_imports() -> None:
    tools_deps = _dependency_names(ROOT / "packages/agent-tools/pyproject.toml")
    for package in PARSER_PACKAGES:
        assert package in tools_deps, f"agent-tools must declare {package}"
    for app in ("apps/agent-runtime", "apps/agent-worker"):
        deps = _dependency_names(ROOT / app / "pyproject.toml")
        assert not (deps & set(PARSER_PACKAGES)), f"{app} must not duplicate parser deps"
    for path in sorted(TOOLS.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        overlap = _top_level_imports(tree) & PARSER_IMPORTS
        assert not overlap, f"{path.relative_to(ROOT)} has top-level parser import {sorted(overlap)}"


def test_agent_core_never_imports_host_tool_definitions() -> None:
    for path in (ROOT / "packages/agent-core/src/muad_agent_core").rglob("*.py"):
        assert "muad_agent_tools" not in _imported_roots(path), path.relative_to(ROOT)


def test_host_tool_construction_is_limited_to_dynamic_mcp() -> None:
    for host in ("agent-runtime", "agent-worker"):
        for path in (ROOT / "apps" / host / "src").rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "ToolDefinition" not in text:
                continue
            for node in ast.walk(ast.parse(text, filename=str(path))):
                if not isinstance(node, ast.Call):
                    continue
                if ast.unparse(node.func).split(".")[-1] != "ToolDefinition":
                    continue
                assert any(
                    kw.arg == "capabilities" and "ToolCapability.MCP_CALL" in ast.unparse(kw.value)
                    for kw in node.keywords
                ), f"Move the built-in tool at {path.relative_to(ROOT)}:{node.lineno} to agent-tools"
