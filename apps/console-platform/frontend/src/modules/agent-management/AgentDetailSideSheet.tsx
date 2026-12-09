import { actionColumn } from '../../components/common/tableLayout';
import { DataTable } from '../../components/common/DataTable';
import { Button, Spin, Tabs, Tag } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';

import { ConfirmAction } from '../../components/common/ConfirmAction';
import { CopyableText } from '../../components/common/CopyableText';
import { DateTimeText } from '../../components/common/DateTimeText';
import { DetailGrid } from '../../components/common/DetailGrid';
import { DetailSideSheet } from '../../components/common/DetailSideSheet';
import { EmptyState } from '../../components/common/EmptyState';
import { ErrorState } from '../../components/common/ErrorState';
import {
  listExternalPlatforms,
  type ExternalPlatformItem
} from '../user-identity/services/users';

import { ChannelFormModal } from './ChannelFormModal';
import { AgentMcpTab, AgentSkillsTab, AgentUsersTab } from './relation/AgentRelationTabs';
import {
  getAgent,
  listAgentChannels,
  listAudits,
  removeAgentChannel,
  type AgentChannelItem,
  type AgentDetail,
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

export function AgentDetailSideSheet(props: AgentDetailSideSheetProps) {
  const { t } = useTranslation();
  const [detail, setDetail] = useState<AgentDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [channels, setChannels] = useState<AgentChannelItem[]>([]);
  // 外部断言平台（配置驱动）：其 `channel`/`display_name` 决定可建入口的通道与展示名。
  const [externalPlatforms, setExternalPlatforms] = useState<ExternalPlatformItem[]>([]);
  const [relationFailed, setRelationFailed] = useState(false);
  const [activeTab, setActiveTab] = useState('basic');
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
    const [channelResult, platformResult] = await Promise.allSettled([
      listAgentChannels(props.agentId, { page: 1, page_size: 100 }),
      listExternalPlatforms()
    ]);
    setChannels(channelResult.status === 'fulfilled' ? channelResult.value.items : []);
    // 平台列表缺失不应影响其它关系数据：失败时退化为「只有内置三通道」。
    setExternalPlatforms(platformResult.status === 'fulfilled' ? platformResult.value : []);
    setRelationFailed(channelResult.status === 'rejected');
    setLoading(false);
  }, [props.agentId]);

  const mutate = async (): Promise<void> => {
    await reload();
    props.onMutated?.();
  };

  // 三个关系 Tab 自行分页/绑定；变更后只刷新详情计数与父级列表，不重拉其它关系全量。
  const handleRelationChanged = useCallback(async (): Promise<void> => {
    try {
      setDetail(await getAgent(props.agentId));
    } catch {
      // 详情计数刷新失败不阻断关系 Tab；Toast 由 ApiClient 展示。
    }
    props.onMutated?.();
  }, [props.agentId, props.onMutated]);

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
          <AgentSkillsTab
            agentId={props.agentId}
            active={activeTab === 'skills'}
            onChanged={handleRelationChanged}
          />
        </Tabs.TabPane>
        <Tabs.TabPane itemKey="mcp" tab={t('agent.detail.tabs.mcp')}>
          <div className="detail-section-title">{t('agent.detail.tabs.mcp')}</div>
          <AgentMcpTab
            agentId={props.agentId}
            active={activeTab === 'mcp'}
            onChanged={handleRelationChanged}
          />
        </Tabs.TabPane>
        <Tabs.TabPane itemKey="users" tab={t('agent.detail.tabs.users')}>
          <div className="detail-section-title">{t('agent.detail.tabs.users')}</div>
          <AgentUsersTab
            agentId={props.agentId}
            active={activeTab === 'users'}
            onChanged={handleRelationChanged}
          />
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
                    record.channel === 'WEBCHAT' ? (
                      <CopyableText
                        display={`/chat/${record.channel_account_id}`}
                        full={`${window.location.origin}/chat/${record.channel_account_id}`}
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
