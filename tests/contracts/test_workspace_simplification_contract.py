"""The workspace quota cleanup page/API/parser/plan surface must stay deleted.

This is a deletion guard for `workspace-quota-simplify`: the cleanup path is the
model + existing workspace shell. A reintroduced management page, HTTP endpoint,
fixed-command parser, or cleanup-plan table would duplicate that path.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

ROOT = Path(__file__).resolve().parents[2]

OLD_PATHS = (
    "apps/agent-runtime/src/muad_agent_runtime/application/workspace_actions.py",
    "apps/agent-runtime/src/muad_agent_runtime/application/workspace_cleanup.py",
    "apps/agent-runtime/src/muad_agent_runtime/application/workspace_conversation.py",
    "apps/agent-runtime/src/muad_agent_runtime/infrastructure/workspace_files.py",
    "apps/agent-runtime/src/muad_agent_runtime/infrastructure/workspace_recovery.py",
    "apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/workspace_cleanup.py",
    "migrations/versions/0067_workspace_cleanup_plan.py",
    "packages/contracts/src/muad_contracts/workspace_recovery.py",
    "apps/console-platform/frontend/src/modules/webchat/components/WorkspaceRecovery.tsx",
    "apps/console-platform/frontend/src/modules/webchat/services/workspaceRecovery.ts",
    "tests/agent_runtime/test_workspace_cleanup_confirmation.py",
    "tests/agent_runtime/test_workspace_recovery_dispatch.py",
    "tests/acceptance/user_skill_sandbox/test_workspace_recovery_execution.py",
    "tests/acceptance/user_skill_sandbox/test_workspace_recount.py",
    "tests/gateway/test_workspace_recovery_conversation.py",
    "tests/frontend/test_workspace_recovery_ui.py",
    "tests/im_connector/test_workspace_recovery_wecom.py",
)

#: These names are specific to the removed management path. Generic existing names
#: such as `workspace_cleanup` (TTL maintenance/audit metric) are deliberately not listed.
FORBIDDEN_SYMBOLS = (
    "WorkspaceRecovery",
    "WorkspaceRecoveryExecutor",
    "workspaceConversation",
    "workspaceRecovery",
    "RecoveryAction",
    "CleanupPlan",
    "workspace_cleanup_plan",
    "workspace_management_url",
    "WORKSPACE_MANAGEMENT_URL",
    "parse_recovery",
    "recount_workspace",
    "WorkspaceOwner",
    "workspace_actions",
    "workspace_cleanup.py",
    "workspace_conversation",
    "workspace_files.py",
    "workspace_recovery",
    "workspace_action",
    "chat.space.",
)

TEXT_SUFFIXES = {".py", ".ts", ".tsx", ".json", ".yaml", ".yml", ".csv", ".env"}
SCAN_ROOTS = (
    ROOT / "apps",
    ROOT / "packages",
    ROOT / "config",
    ROOT / "migrations",
    ROOT / "docs" / "configuration-inventory.csv",
)
SKIP_PARTS = {"node_modules", "__pycache__", "dist", ".venv"}


def _text_files() -> list[Path]:
    files: list[Path] = []
    for root in SCAN_ROOTS:
        if root.is_file():
            files.append(root)
            continue
        for path in root.rglob("*"):
            if any(part in SKIP_PARTS for part in path.parts):
                continue
            if path.is_file() and path.suffix in TEXT_SUFFIXES:
                files.append(path)
    return files


def test_removed_management_paths_are_absent() -> None:
    for relative in OLD_PATHS:
        assert not (ROOT / relative).exists(), f"removed workspace management path came back: {relative}"


def test_removed_management_symbols_are_absent_from_source() -> None:
    hits: list[str] = []
    for path in _text_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for symbol in FORBIDDEN_SYMBOLS:
            if symbol in text:
                hits.append(f"{path.relative_to(ROOT)}: {symbol}")
    assert not hits, "workspace management surface reappeared:\n" + "\n".join(hits)


def test_quota_catalog_points_to_dialogue_cleanup_only() -> None:
    catalog = (ROOT / "config/api-messages.yaml").read_text(encoding="utf-8")
    assert "管理工作区" not in catalog
    assert "重新统计用量" not in catalog
    assert "清理工作区" in catalog
    assert "clean up workspace" in catalog


def test_workspace_shell_and_quota_reads_still_exist() -> None:
    workspace_store = ROOT / "packages/agent-core/src/muad_agent_core/sandbox/workspace.py"
    workspace_shell = ROOT / "packages/agent-core/src/muad_agent_core/sandbox/workspace_shell.py"
    from muad_agent_core.sandbox import WorkspaceQuotaExceeded, WorkspaceQuotaPolicy, WorkspaceUsage

    assert "self._metadata.acquire_with_quota(" in workspace_store.read_text(encoding="utf-8")
    with pytest.raises(WorkspaceQuotaExceeded):
        WorkspaceQuotaPolicy(10, 10, 2).ensure_allowed(WorkspaceUsage(1), WorkspaceUsage(11))
    assert "WorkspaceShellRunner" in workspace_shell.read_text(encoding="utf-8")
