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


def test_mcp_and_user_tabs_use_shared_pagination_and_available_endpoints() -> None:
    """[S-01][S-02][S-03][E-02][B-03] MCP/用户授权 Tab 同一套分页与 available 查询。"""
    tab = _source("relation/AgentRelationTabs.tsx")
    for component in ("AgentMcpTab", "AgentUsersTab"):
        assert component in tab
    for service in ("listAvailableAgentMcps", "listAvailableAgentUsers"):
        assert service in tab
    assert "bind-mcp-select" in tab
    assert "grant-user-select" in tab
    assert "isAdmin" in tab  # 用户授权下拉仅 ADMIN 渲染
    services = _source("services/agents.ts")
    assert "/agents/${id}/available-mcps" in services
    assert "/agents/${id}/available-users" in services


def test_channels_tab_is_paged_and_keeps_channel_form() -> None:
    """[S-01][S-04][E-01][B-01] IM 接入 Tab 分页；创建/编辑仍走 ChannelFormModal。"""
    tab = _source("relation/AgentRelationTabs.tsx")
    assert "AgentChannelsTab" in tab
    assert "listAgentChannels" in tab
    assert "ChannelFormModal" in tab
    assert "create-channel" in tab
    assert "PaginationFooter" in tab
    assert "agent.relation.noChannels" in tab


def test_relation_tables_use_field_specific_column_widths() -> None:
    """四个关系表格按字段分配列宽，不再全部落回默认 176；使用 Semi 原生滚动。"""
    tab = _source("relation/AgentRelationTabs.tsx")
    for table in ("AgentSkillItem", "AgentMcpItem", "AgentGrantItem", "AgentChannelItem"):
        assert f"<DataTable<{table}" in tab
    assert "columnGrowth=" not in tab
    assert tab.count("scroll={{ y: 'calc(100vh - 380px)' }}") == 4
    assert "agent-relation-table" not in tab
    for fragment in (
        "width: 286",
        "width: 301",
        "width: 255",
        "width: 337",
        "width: 140",
        "width: 190",
        "width: 175",
        "width: 77",
        "actionColumn(90)",
        "actionColumn(110)",
        "actionColumn(130)",
    ):
        assert fragment in tab
    styles = (ROOT / "apps/console-platform/frontend/src/styles/app.css").read_text(
        encoding="utf-8"
    )
    assert ".agent-relation-table" not in styles


def test_sheet_unmounts_on_close_so_pages_reset() -> None:
    """[S-01] 关闭重开：抽屉按 agentId 条件挂载，分页状态随卸载重置回第 1 页。"""
    page = _source("AgentPage.tsx")
    assert "{detailId ? (" in page
    assert "key={detailId}" in page


def test_shell_no_longer_loads_all_relations() -> None:
    """[B-01] Shell 不再全量加载四个关系；四个 Tab 首次激活才取数。"""
    shell = _source("AgentDetailSideSheet.tsx")
    for component in (
        "<AgentSkillsTab",
        "<AgentMcpTab",
        "<AgentUsersTab",
        "<AgentChannelsTab"
    ):
        assert component in shell
    for symbol in (
        "listAgentSkills",
        "listAgentMcps",
        "listAgentUsers",
        "listAgentChannels",
        "loadAllRelationItems",
        "excludedValues",
        "ChannelFormModal"
    ):
        assert symbol not in shell
    for tab in ("skills", "mcp", "users", "channels"):
        assert f"active={{activeTab === '{tab}'}}" in shell
    services = _source("services/agents.ts")
    assert "loadAllRelationItems" not in services
