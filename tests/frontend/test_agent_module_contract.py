"""[S-10][E-09][RULE-ui/front/i18n-001] Agent 列表/表单前端契约测试。"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "apps/console-platform/frontend/src/modules/agent-management"
LOCALES = ROOT / "apps/console-platform/frontend/src/locales"


def _source(name: str) -> str:
    return (MODULE / name).read_text(encoding="utf-8")


def test_agent_page_layout_and_common_components() -> None:
    """[RULE-ui-001] 左上操作 + 右上搜索筛选 + RemoteTable；主展示字段打开详情。"""
    source = _source("AgentPage.tsx")
    for component in (
        "ModuleToolbar",
        "RemoteTable",
        "PageHeader",
        "EmptyState",
        "ErrorState",
        "DateTimeText",
    ):
        assert component in source
    assert 'data-testid="create-agent"' in source
    assert "setDetailId" in source
    assert "actions={" in source and "search={" in source
    assert "requestSeq" in source
    assert "keywordInput" in source and "onEnterPress" in source
    assert "CopyableText" in source
    assert "agent.actions.copyId" in source
    assert "key={detailId}" in source


def test_agent_list_has_aggregate_columns_and_no_pod_info() -> None:
    """列表列：资源数/通道数/授权数/revision；无 Pod/replica 字段。"""
    source = _source("AgentPage.tsx")
    for field in ("skill_count", "mcp_count", "channel_count", "user_count", "revision"):
        assert field in source
    assert "pod" not in source.lower()


def test_agent_form_carries_expected_revision() -> None:
    """[RULE-snapshot 引用] 编辑表单携带 expected_revision。"""
    source = _source("services/agents.ts")
    assert "expected_revision" in source
    form = _source("AgentFormModal.tsx")
    assert "expected_revision: props.agent.revision" in form


def test_agent_form_key_conflict_keeps_modal() -> None:
    """[E-09] key 冲突：字段级错误 + catch 保留 Modal，本地表单不被覆盖。"""
    source = _source("AgentFormModal.tsx")
    assert "apiErrorBody" in source
    assert "AGENT_KEY_EXISTS" in source
    assert "setError('key'" in source
    assert "props.onSaved()" in source
    assert "catch (error)" in source
    assert "props.onCancel()" not in source.split("catch (error)")[1].split("}")[0]


def test_agent_create_sends_idempotency_key() -> None:
    """[RULE-api-002 前端配合] 创建带 Idempotency-Key，且使用 newRequestId 兜底。"""
    services = _source("services/agents.ts")
    assert "Idempotency-Key" in services
    form = _source("AgentFormModal.tsx")
    assert "newRequestId()" in form
    assert "crypto.randomUUID" not in form


def test_agent_no_direct_http() -> None:
    """[RULE-front-001] 组件不裸用 axios/fetch。"""
    for name in ("AgentPage.tsx", "AgentFormModal.tsx", "AgentDetailSideSheet.tsx"):
        source = _source(name)
        assert "axios" not in source
        assert "fetch(" not in source


def test_agent_i18n_keys_bilingual() -> None:
    """[RULE-i18n-001] 模块内所有静态 t('key') 必须在 zh-CN/en-US 同时存在。"""
    import re

    zh = json.loads((LOCALES / "zh-CN.json").read_text(encoding="utf-8"))
    en = json.loads((LOCALES / "en-US.json").read_text(encoding="utf-8"))
    required = [
        "agent.title",
        "agent.actions.create",
        "agent.columns.skillCount",
        "agent.columns.mcpCount",
        "agent.columns.channelCount",
        "agent.columns.userCount",
        "agent.form.instructions",
        "agent.form.modelHint",
        "agent.channel.channel",
        "agent.channel.channelWecom",
        "agent.channel.channelWebchat",
        "agent.channel.entryKey",
        "agent.relation.chatLink",
        "agent.channel.copyChatLink",
    ]
    for key in required:
        assert key in zh, f"zh-CN 缺 {key}"
        assert key in en, f"en-US 缺 {key}"
    assert zh["agent.form.instructions"] == "系统 Prompt"

    keys: set[str] = set()
    for path in MODULE.rglob("*.tsx"):
        keys |= set(re.findall(r"(?<![A-Za-z_])t\(\s*'([^']+)'", path.read_text(encoding="utf-8")))
    static_keys = {key for key in keys if "${" not in key}
    assert static_keys
    for locale, data in (("zh-CN", zh), ("en-US", en)):
        missing = sorted(key for key in static_keys if key not in data)
        assert not missing, f"{locale} 缺少词条: {missing}"


def test_agent_route_registered() -> None:
    app = (ROOT / "apps/console-platform/frontend/src/App.tsx").read_text(encoding="utf-8")
    assert '<Route path="agents" element={<AgentPage />} />' in app


def test_channel_form_supports_webchat_entries() -> None:
    """[S-10] IM 接入表单可选 WEBCHAT：网页入口不要求/不提交 Bot Secret。"""
    source = _source("ChannelFormModal.tsx")
    assert "'WEBCHAT'" in source and "'MSSWWEB'" in source
    assert 'field="channel"' in source
    assert "disabled={props.channel !== null}" in source, "编辑已有入口时通道不可改"
    assert "channel," in source and "values.channel" in source, "创建时通道按表单值提交"
    # 无 secret 通道（WEBCHAT / 外部断言平台通道）不渲染 secret 输入、不提交 secret。
    # `isSecretless` 现按「内置 ∪ 外部平台通道」动态判定（externalChannels）。
    assert "!secretless ?" in source, "无 secret 通道不渲染 secret 字段"
    assert "if (!isSecretless(channel, externalChannels)) {" in source, "只有企微入口提交 secret"
    assert "function isSecretless(kind: ChannelKind, externalChannels: ExternalChannelOption[])" in source


def test_channel_form_offers_msswweb_entries() -> None:
    """[S-01] FEAT-11：Agent 页要能新建 MSSWWEB 入口（无 secret，填 bot_id）。

    通道下拉现为「本地通道（WECOM/WEBCHAT）内置 + 所有外部断言平台从 Secret 配置动态读」；
    MSSWWEB 不再写死在内置项里，而是随 `/external-platforms` 返回的 `channel` 动态出现。
    这条守住：通道名不是封闭字面量、外部通道走配置驱动、内置不再硬编码 MSSWWEB。
    """
    source = _source("ChannelFormModal.tsx")
    # 通道名开放为 string（配置驱动外部平台通道），不再是封闭联合字面量。
    assert "type ChannelKind = string" in source
    # 下拉项 = 内置本地通道 + 外部平台通道。
    assert "optionList={channelOptions}" in source
    assert "externalChannels" in source
    # 内置项只留 WECOM/WEBCHAT，MSSWWEB 不再是写死的内置项（应从 Secret 动态读）。
    assert "const builtinOptions" in source
    assert "{ value: MSSWWEB_CHANNEL, label: t('agent.channel.channelMsswweb') }" not in source
    # 不能再用「非 WEBCHAT 即 WECOM」的归一，否则选中外部通道会被改写成 WECOM 建出去。
    assert "values.channel === WEBCHAT_CHANNEL ? WEBCHAT_CHANNEL : DEFAULT_CHANNEL" not in source
    assert "return raw && raw.trim() ? raw : DEFAULT_CHANNEL;" in source


def test_channel_list_renders_msswweb_label() -> None:
    """[FEAT-11] 入口列表要显示 MSSWWEB 的可读名称，而不是原始枚举值。

    展示名现由 `channelLabelOf` 统一解析（内置走 i18n、外部平台通道走 `display_name`）。
    """
    source = _source("relation/AgentRelationTabs.tsx")
    assert "channelLabelOf" in source
    assert "value === 'MSSWWEB'" in source
    assert "agent.channel.channelMsswweb" in source
    assert "externalPlatforms?.find((p) => p.channel === value)" in source
    # 建入口时 MSSWWEB 不再当内置特例剔除——外部平台通道（含 MSSWWEB）全部从配置来。
    assert "p.channel !== 'MSSWWEB'" not in source


def test_webchat_entry_exposes_chat_link() -> None:
    """[S-10] WEBCHAT 入口在列表中给出同源聊天地址，复制值带 origin。"""
    source = _source("relation/AgentRelationTabs.tsx")
    assert "import { CopyableText }" in source
    assert "record.channel === 'WEBCHAT'" in source
    assert "`/chat/${record.channel_account_id}`" in source
    assert "`${window.location.origin}/chat/${record.channel_account_id}`" in source
    assert "agent.channel.copyChatLink" in source
