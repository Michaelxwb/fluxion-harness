import { actionColumn } from '../../components/common/tableLayout';
import { DataTable } from '../../components/common/DataTable';
import { Button, Select, Spin, Tabs, Tag } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';

import { useAuth } from '../../auth/AuthContext';
import { ConfirmAction } from '../../components/common/ConfirmAction';
import { CopyableText } from '../../components/common/CopyableText';
import { DateTimeText } from '../../components/common/DateTimeText';
import { DetailGrid } from '../../components/common/DetailGrid';
import { DetailSideSheet } from '../../components/common/DetailSideSheet';
import { EmptyState } from '../../components/common/EmptyState';
import { ErrorState } from '../../components/common/ErrorState';
import {
  listExternalPlatforms,
  listUsers,
  type ExternalPlatformItem
} from '../user-identity/services/users';

import { ChannelFormModal } from './ChannelFormModal';
import {
  bindMcp,
  bindSkill,
  getAgent,
  grantAgentUser,
  listAgentChannels,
  listAgentMcps,
  listAgentSkills,
  listAgentUsers,
  listAudits,
  loadAllRelationItems,
  removeAgentChannel,
  revokeAgentUser,
  unbindMcp,
  unbindSkill,
  type AgentChannelItem,
  type AgentDetail,
  type AgentGrantItem,
  type AgentMcpItem,
  type AgentSkillItem,
  type AuditItem
} from './services/agents';

export interface AgentDetailSideSheetProps {
  agentId: string;
  reloadKey?: number;
  onClose(): void;
  onMutated?(): void;
}

function recentActivityColumns(t: TFunction) {
  return [
    {
      title: t('agent.detail.activityTime'), dataIndex: 'create_time',
      render: (value: string) => <DateTimeText value={value} />
    },
    {
      title: t('agent.detail.activityUser'), dataIndex: 'actor_display_name',
      render: (value: string | null, record: AuditItem) => value ?? record.actor_user_id
    },
    {
      title: t('agent.detail.activityAction'), dataIndex: 'action',
      render: (value: string) => (
        <span title={value}>{t(`agent.activity.action.${value}`, { defaultValue: value })}</span>
      )
    },
    {
      title: t('agent.detail.activityTarget'), dataIndex: 'resource_type',
      render: (value: string) => (
        <span title={value}>{t(`agent.activity.target.${value}`, {
          defaultValue: t(`audit.resourceType.${value}`, { defaultValue: value })
        })}</span>
      )
    },
    {
      title: t('agent.detail.activityResult'), dataIndex: 'result_status',
      render: (value: string) => t(`audit.resultStatus.${value}`, { defaultValue: value })
    }
  ];
}

function RecentActivity({ agentId }: { agentId: string }) {
  const { t } = useTranslation();
  const [items, setItems] = useState<AuditItem[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [reloadToken, setReloadToken] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setItems(null);
    setFailed(false);
    listAudits({ resource_id: agentId, page: 1, page_size: 6 })
      .then((page) => {
        if (!cancelled) {
          setItems(page.items);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setFailed(true);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [agentId, reloadToken]);

  if (failed) {
    return <ErrorState onRetry={() => setReloadToken((token) => token + 1)} />;
  }
  if (items === null) {
    return <Spin />;
  }
  if (items.length === 0) {
    return <EmptyState title={t('agent.detail.noActivity')} />;
  }
  return (
    <DataTable<AuditItem>
      className="agent-recent-activity"
      rowKey="id"
      size="small"
      pagination={false}
      dataSource={items}
      columns={recentActivityColumns(t)}
    />
  );
}

function RelationPicker({
  onLoad,
  onSelect,
  testId,
  refreshToken,
  excludedValues,
  disabled
}: {
  onLoad: () => Promise<Array<{ value: string; label: string }>>;
  onSelect: (value: string) => Promise<void>;
  testId: string;
  refreshToken: number;
  excludedValues: readonly string[];
  disabled: boolean;
}) {
  const { t } = useTranslation();
  const [options, setOptions] = useState<Array<{ value: string; label: string }>>([]);
  const [picked, setPicked] = useState<string | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const availableOptions = useMemo(() => {
    const excluded = new Set(excludedValues);
    return options.filter((option) => !excluded.has(option.value));
  }, [options, excludedValues]);

  useEffect(() => {
    if (picked && !availableOptions.some((option) => option.value === picked)) {
      setPicked(undefined);
    }
  }, [picked, availableOptions]);

  useEffect(() => {
    let cancelled = false;
    setFailed(false);
    onLoad()
      .then((loaded) => {
        if (!cancelled) {
          setOptions(loaded);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setOptions([]);
          setFailed(true);
        }
      });
    return () => {
      cancelled = true;
    };
    // onLoad 为父级内联函数，仅在挂载/候选刷新令牌变化时加载
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshToken]);

  const add = async (): Promise<void> => {
    if (!picked || disabled || !availableOptions.some((option) => option.value === picked)) {
      return;
    }
    setBusy(true);
    try {
      await onSelect(picked);
      setPicked(undefined);
    } catch {
      // [E-10] 目标资源不存在：Toast 由 ApiClient，保持当前 Tab
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="detail-toolbar">
      <Select
        data-testid={testId}
        style={{ width: 300, maxWidth: '100%' }}
        showClear
        filter
        placeholder={failed ? t('agent.relation.optionsFailed') : t('agent.relation.pickPlaceholder')}
        optionList={availableOptions}
        disabled={disabled || failed || busy}
        value={picked}
        onChange={(value) => setPicked(value ? String(value) : undefined)}
      />
      <Button theme="solid" loading={busy} disabled={disabled || failed || !picked} onClick={() => void add()}>
        {t('agent.relation.add')}
      </Button>
    </div>
  );
}

export function AgentDetailSideSheet(props: AgentDetailSideSheetProps) {
  const { t } = useTranslation();
  const { account } = useAuth();
  const isAdmin = account?.role === 'ADMIN';
  const [detail, setDetail] = useState<AgentDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [skills, setSkills] = useState<AgentSkillItem[]>([]);
  const [mcps, setMcps] = useState<AgentMcpItem[]>([]);
  const [grants, setGrants] = useState<AgentGrantItem[]>([]);
  const [channels, setChannels] = useState<AgentChannelItem[]>([]);
  // 外部断言平台（配置驱动）：其 `channel`/`display_name` 决定可建入口的通道与展示名。
  const [externalPlatforms, setExternalPlatforms] = useState<ExternalPlatformItem[]>([]);
  const [relationFailed, setRelationFailed] = useState(false);
  const [activeTab, setActiveTab] = useState('basic');
  const [pickerToken, setPickerToken] = useState(0);
  const [channelFormVisible, setChannelFormVisible] = useState(false);
  const [editingChannel, setEditingChannel] = useState<AgentChannelItem | null>(null);

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      const loaded = await getAgent(props.agentId);
      setDetail(loaded);
      setFailed(false);
    } catch {
      setDetail(null);
      setFailed(true);
      setLoading(false);
      return;
    }
    const [skillResult, mcpResult, grantResult, channelResult, platformResult] =
      await Promise.allSettled([
        loadAllRelationItems((params) => listAgentSkills(props.agentId, params)),
        loadAllRelationItems((params) => listAgentMcps(props.agentId, params)),
        loadAllRelationItems((params) => listAgentUsers(props.agentId, params)),
        listAgentChannels(props.agentId, { page: 1, page_size: 100 }),
        listExternalPlatforms()
      ]);
    setSkills(skillResult.status === 'fulfilled' ? skillResult.value : []);
    setMcps(mcpResult.status === 'fulfilled' ? mcpResult.value : []);
    setGrants(grantResult.status === 'fulfilled' ? grantResult.value : []);
    setChannels(channelResult.status === 'fulfilled' ? channelResult.value.items : []);
    // 平台列表缺失不应影响其它关系数据：失败时退化为「只有内置三通道」。
    setExternalPlatforms(platformResult.status === 'fulfilled' ? platformResult.value : []);
    setRelationFailed(
      [skillResult, mcpResult, grantResult, channelResult].some(
        (result) => result.status === 'rejected'
      )
    );
    setLoading(false);
  }, [props.agentId]);

  const mutate = async (): Promise<void> => {
    await reload();
    setPickerToken((token) => token + 1);
    props.onMutated?.();
  };

  useEffect(() => {
    void reload();
  }, [reload, props.reloadKey]);

  if (failed) {
    return (
      <DetailSideSheet
        visible
        title=""
        activeTab={activeTab}
        onTabChange={setActiveTab}
        onCancel={props.onClose}
      >
        <Tabs.TabPane itemKey="basic" tab={t('agent.detail.tabs.basic')}>
          <ErrorState onRetry={() => void reload()} />
        </Tabs.TabPane>
      </DetailSideSheet>
    );
  }

  // 通道展示名：内置三通道走 i18n，其余（外部平台通道）用平台 `display_name`，兜底为通道名。
  // 通道展示名：本地通道（WECOM/WEBCHAT）走 i18n；外部断言平台通道（含 MSSWWEB）优先用
  // Secret 配置的 `display_name`（配置驱动），查不到再退回 i18n/原始值。
  const channelLabelOf = (value: string): string => {
    const match = externalPlatforms.find((p) => p.channel === value);
    const label = match?.display_name?.trim();
    if (label) return label;
    if (value === 'WEBCHAT') return t('agent.channel.channelWebchat');
    if (value === 'MSSWWEB') return t('agent.channel.channelMsswweb');
    if (value === 'WECOM') return t('agent.channel.channelWecom');
    return value;
  };
  // 传给建/改入口弹窗的外部通道选项（与内置重名由弹窗内部去重）。
  // 外部断言平台通道（含 MSSWWEB）全部来自 `/external-platforms`（Secret 配置），
  // 不再把 MSSWWEB 当内置特例剔除——下拉开什么由 Secret 决定。
  const externalChannelOptions = externalPlatforms
    .filter((p) => p.channel)
    .map((p) => ({ channel: p.channel, label: p.display_name || p.channel }));

  return (
    <>
      <DetailSideSheet
        visible
        title={detail?.name ?? ''}
        subtitle={detail?.key ?? ''}
        activeTab={activeTab}
        onTabChange={setActiveTab}
        onCancel={props.onClose}
      >
        <Tabs.TabPane itemKey="basic" tab={t('agent.detail.tabs.basic')}>
          {loading || detail === null ? (
            <Spin />
          ) : (
            <>
              <div className="detail-section-title">{t('agent.detail.tabs.basic')}</div>
              <DetailGrid
                items={[
                  { label: t('agent.form.key'), value: detail.key },
                  { label: t('agent.form.name'), value: detail.name },
                  { label: t('agent.form.model'), value: detail.model_name },
                  { label: t('agent.detail.revision'), value: detail.revision },
                  {
                    label: t('agent.columns.enabled'),
                    value: t(`common.status.${detail.enabled ? 'enabled' : 'disabled'}`)
                  },
                  { label: t('agent.detail.skillCount'), value: detail.skill_count },
                  { label: t('agent.detail.mcpCount'), value: detail.mcp_count },
                  { label: t('agent.detail.channelCount'), value: detail.channel_count },
                  { label: t('agent.detail.userCount'), value: detail.user_count },
                  { fullWidth: true, label: t('agent.form.instructions'), value: detail.instructions }
                ]}
              />
              <div className="detail-section-title">{t('agent.detail.recentActivity')}</div>
              <RecentActivity agentId={detail.id} />
            </>
          )}
        </Tabs.TabPane>
        <Tabs.TabPane itemKey="skills" tab={t('agent.detail.tabs.skills')}>
          <div className="detail-section-title">{t('agent.detail.tabs.skills')}</div>
          {relationFailed ? <ErrorState onRetry={() => void reload()} /> : null}
          <RelationPicker
            testId="bind-skill-select"
            refreshToken={pickerToken}
            excludedValues={skills.map((skill) => skill.skill_id)}
            disabled={loading || relationFailed}
            onLoad={async () => {
              const { listSkills } = await import('../skill-management/services/skills');
              const items = await loadAllRelationItems(listSkills);
              // 系统 Skill 全局生效，不需要（也不允许）绑定。
              return items
                .filter((s) => s.source !== 'SYSTEM')
                .map((s) => ({ value: s.id, label: `${s.name}（${s.key}）` }));
            }}
            onSelect={async (value) => {
              await bindSkill(props.agentId, value);
              await mutate();
            }}
          />
          {skills.length === 0 ? (
            <EmptyState title={t('common.empty')} />
          ) : (
            <DataTable<AgentSkillItem>
              rowKey="skill_id"
              size="small"
              pagination={false}
              dataSource={skills}
              columns={[
                { title: t('agent.relation.name'), dataIndex: 'name' },
                { title: t('agent.relation.key'), dataIndex: 'key' },
                { title: t('agent.relation.version'), dataIndex: 'current_artifact_version' },
                {
                  title: t('agent.relation.enabled'),
                  dataIndex: 'enabled',
                  render: (v: boolean) => (
                    <Tag color={v ? 'green' : 'grey'}>{t(`common.status.${v ? 'enabled' : 'disabled'}`)}</Tag>
                  )
                },
                {
                  ...actionColumn(),
                  title: t('agent.columns.actions'),
                  render: (_: unknown, record: AgentSkillItem) => (
                    <ConfirmAction
                      title={t('agent.relation.confirmUnbind')}
                      onConfirm={async () => {
                        await unbindSkill(props.agentId, record.skill_id);
                        await mutate();
                      }}
                    >
                      {t('agent.relation.unbind')}
                    </ConfirmAction>
                  )
                }
              ]}
            />
          )}
        </Tabs.TabPane>
        <Tabs.TabPane itemKey="mcp" tab={t('agent.detail.tabs.mcp')}>
          <div className="detail-section-title">{t('agent.detail.tabs.mcp')}</div>
          {relationFailed ? <ErrorState onRetry={() => void reload()} /> : null}
          <RelationPicker
            testId="bind-mcp-select"
            refreshToken={pickerToken}
            excludedValues={mcps.map((mcp) => mcp.mcp_server_id)}
            disabled={loading || relationFailed}
            onLoad={async () => {
              const { listMcpServers } = await import('../mcp-management/services/mcpServers');
              const items = await loadAllRelationItems(listMcpServers);
              return items.map((m) => ({ value: m.mcp_id, label: `${m.name}（${m.key}）` }));
            }}
            onSelect={async (value) => {
              await bindMcp(props.agentId, value);
              await mutate();
            }}
          />
          {mcps.length === 0 ? (
            <EmptyState title={t('common.empty')} />
          ) : (
            <DataTable<AgentMcpItem>
              rowKey="mcp_server_id"
              size="small"
              pagination={false}
              dataSource={mcps}
              columns={[
                { title: t('agent.relation.name'), dataIndex: 'name' },
                { title: t('agent.relation.key'), dataIndex: 'key' },
                { title: t('agent.relation.toolCount'), dataIndex: 'tool_count' },
                {
                  title: t('agent.relation.enabled'),
                  dataIndex: 'enabled',
                  render: (v: boolean) => (
                    <Tag color={v ? 'green' : 'grey'}>{t(`common.status.${v ? 'enabled' : 'disabled'}`)}</Tag>
                  )
                },
                {
                  ...actionColumn(),
                  title: t('agent.columns.actions'),
                  render: (_: unknown, record: AgentMcpItem) => (
                    <ConfirmAction
                      title={t('agent.relation.confirmUnbind')}
                      onConfirm={async () => {
                        await unbindMcp(props.agentId, record.mcp_server_id);
                        await mutate();
                      }}
                    >
                      {t('agent.relation.unbind')}
                    </ConfirmAction>
                  )
                }
              ]}
            />
          )}
        </Tabs.TabPane>
        <Tabs.TabPane itemKey="users" tab={t('agent.detail.tabs.users')}>
          <div className="detail-section-title">{t('agent.detail.tabs.users')}</div>
          {relationFailed ? <ErrorState onRetry={() => void reload()} /> : null}
          {isAdmin ? <RelationPicker
            testId="grant-user-select"
            refreshToken={pickerToken}
            excludedValues={grants.map((grant) => grant.user_id)}
            disabled={loading || relationFailed}
            onLoad={async () => {
              const items = await loadAllRelationItems(listUsers);
              return items.map((user) => ({
                value: user.id,
                label: `${user.display_name}（${user.user_code}）`
              }));
            }}
            onSelect={async (value) => {
              await grantAgentUser(props.agentId, value);
              await mutate();
            }}
          /> : null}
          {grants.length === 0 ? (
            <EmptyState title={t('common.empty')} />
          ) : (
            <DataTable<AgentGrantItem>
              rowKey="user_id"
              size="small"
              pagination={false}
              dataSource={grants}
              columns={[
                { title: t('agent.relation.userCode'), dataIndex: 'user_code' },
                { title: t('agent.relation.displayName'), dataIndex: 'display_name' },
                {
                  title: t('agent.relation.grantedAt'),
                  dataIndex: 'granted_at',
                  render: (v: string) => <DateTimeText value={v} />
                },
                {
                  ...actionColumn(),
                  title: t('agent.columns.actions'),
                  render: (_: unknown, record: AgentGrantItem) => isAdmin ? (
                    <ConfirmAction
                      title={t('agent.relation.confirmRevoke')}
                      onConfirm={async () => {
                        await revokeAgentUser(props.agentId, record.user_id);
                        await mutate();
                      }}
                    >
                      {t('agent.relation.revoke')}
                    </ConfirmAction>
                  ) : null
                }
              ]}
            />
          )}
        </Tabs.TabPane>
        <Tabs.TabPane itemKey="channels" tab={t('agent.detail.tabs.channels')}>
          <div className="detail-section-title">{t('agent.detail.tabs.channels')}</div>
          <Button
            theme="solid"
            data-testid="create-channel"
            style={{ marginBottom: 12 }}
            onClick={() => {
              setEditingChannel(null);
              setChannelFormVisible(true);
            }}
          >
            {t('agent.channel.create')}
          </Button>
          {relationFailed ? <ErrorState onRetry={() => void reload()} /> : null}
          {channels.length === 0 ? (
            <EmptyState title={t('common.empty')} description={t('agent.relation.noChannels')} />
          ) : (
            <DataTable<AgentChannelItem>
              rowKey="channel_account_id"
              size="small"
              pagination={false}
              dataSource={channels}
              columns={[
                { title: t('agent.relation.channelName'), dataIndex: 'name' },
                { title: t('agent.relation.botId'), dataIndex: 'bot_id' },
                {
                  title: t('agent.relation.channel'),
                  dataIndex: 'channel',
                  render: (value: string) => channelLabelOf(value)
                },
                {
                  title: t('agent.relation.chatLink'),
                  dataIndex: 'channel_account_id',
                  render: (_: unknown, record: AgentChannelItem) =>
                    record.channel === 'WEBCHAT' && record.channel_account_id ? (
                      <CopyableText
                        display={`/chat/${record.channel_account_id}`}
                        full={`${window.location.origin}/chat/${record.channel_account_id}`}
                        href={`${window.location.origin}/chat/${record.channel_account_id}`}
                        copyLabel={t('agent.channel.copyChatLink')}
                      />
                    ) : (
                      '-'
                    )
                },
                {
                  title: t('agent.relation.secretConfigured'),
                  dataIndex: 'secret_configured',
                  render: (v: boolean, record: AgentChannelItem) =>
                    record.channel === 'WEBCHAT' ? (
                      '-'
                    ) : (
                      <Tag color={v ? 'green' : 'grey'}>
                        {t(v ? 'agent.channel.secretConfigured' : 'agent.channel.secretMissing')}
                      </Tag>
                    )
                },
                {
                  title: t('agent.relation.enabled'),
                  dataIndex: 'enabled',
                  render: (v: boolean) => (
                    <Tag color={v ? 'green' : 'grey'}>{t(`common.status.${v ? 'enabled' : 'disabled'}`)}</Tag>
                  )
                },
                {
                  ...actionColumn(),
                  title: t('agent.columns.actions'),
                  render: (_: unknown, record: AgentChannelItem) => (
                    <>
                      <Button
                        theme="borderless"
                        onClick={() => {
                          setEditingChannel(record);
                          setChannelFormVisible(true);
                        }}
                      >
                        {t('agent.relation.editChannel')}
                      </Button>
                      <ConfirmAction
                        title={t('agent.relation.confirmRemoveChannel')}
                        onConfirm={async () => {
                          await removeAgentChannel(props.agentId, record.channel_account_id);
                          await mutate();
                        }}
                      >
                        {t('agent.relation.remove')}
                      </ConfirmAction>
                    </>
                  )
                }
              ]}
            />
          )}
        </Tabs.TabPane>
      </DetailSideSheet>
      <ChannelFormModal
        visible={channelFormVisible}
        agentId={props.agentId}
        channel={editingChannel}
        externalChannels={externalChannelOptions}
        onCancel={() => {
          setChannelFormVisible(false);
          setEditingChannel(null);
        }}
        onSaved={() => {
          setChannelFormVisible(false);
          setEditingChannel(null);
          void mutate();
        }}
      />
    </>
  );
}
