"""[S-01][S-03][S-04][E-01][B-01][B-03] Agent 详情关系分页契约。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "apps/console-platform/frontend/src/modules/agent-management"
COMMON = ROOT / "apps/console-platform/frontend/src/components/common"


def _source(name: str) -> str:
    return (MODULE / name).read_text(encoding="utf-8")


def test_shared_page_state_defaults_to_fifteen() -> None:
    """[S-01][B-03] 关系 Tab 默认 15 条；空页回落到最后合法页。"""
    hook = _source("relation/usePagedRelation.ts")
    assert "options.pageSize ?? 15" in hook
    assert "requestSeq" in hook
    assert "lastPage" in hook
    assert "setPageState(lastPage)" in hook
    footer = (COMMON / "PaginationFooter.tsx").read_text(encoding="utf-8")
    assert "[15, 30, 50, 100]" in footer


def test_remote_picker_uses_server_search_without_excluded_values() -> None:
    """[S-03][B-02][B-03] 下拉走服务端过滤/远程搜索，默认 15，无前端差集。"""
    picker = _source("relation/RemoteRelationPicker.tsx")
    assert "remote" in picker
    assert "onSearch" in picker
    assert "300" in picker
    assert "props.pageSize ?? 15" in picker
    assert "excludedValues" not in picker
    assert "agent.relation.moreHint" in picker


def test_skill_tab_is_paged_and_uses_available_endpoint() -> None:
    """[S-01][S-03][B-01] Skill Tab 使用共享分页与 available 查询，不再全量加载。"""
    tab = _source("relation/AgentRelationTabs.tsx")
    assert "usePagedRelation" in tab
    assert "PaginationFooter" in tab
    assert "bind-skill-select" in tab
    assert "listAvailableAgentSkills" in tab
    assert "loadAllRelationItems" not in tab
    services = _source("services/agents.ts")
    assert "/agents/${id}/available-skills" in services
    assert "listAvailableAgentSkills" in services


def test_shell_no_longer_loads_all_skills() -> None:
    """[B-01] Shell 不再全量加载 Skill；Skill Tab 首次激活才取数。"""
    shell = _source("AgentDetailSideSheet.tsx")
    assert "<AgentSkillsTab" in shell
    assert "listAgentSkills" not in shell
    assert "excludedValues={skills" not in shell
    assert "active={activeTab === 'skills'}" in shell
