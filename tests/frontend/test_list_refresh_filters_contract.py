"""带筛选的列表统一使用刷新按钮，实际请求由 list-actions.spec.ts 验证。"""

import re
from pathlib import Path

MODULES = Path(__file__).resolve().parents[2] / "apps/console-platform/frontend/src/modules"


def test_filtered_lists_use_one_shared_refresh_button() -> None:
    for relative in (
        "agent-management/AgentPage.tsx",
        "skill-management/SkillPage.tsx",
        "mcp-management/McpPage.tsx",
        "project-platform/PlatformPage.tsx",
        "user-identity/UserPage.tsx",
        "model-management/ModelPage.tsx",
        "task-schedule/TaskPage.tsx",
        "audit-observability/components/AuditFilterBar.tsx",
    ):
        source = (MODULES / relative).read_text(encoding="utf-8")
        assert len(re.findall(r'<ListActionButton\b[^>]*\baction="refresh"', source)) == 1, relative
