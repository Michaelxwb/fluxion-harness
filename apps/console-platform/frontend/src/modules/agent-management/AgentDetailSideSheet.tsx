import { DataTable } from '../../components/common/DataTable';
import { Spin, Tabs } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';

import { DateTimeText } from '../../components/common/DateTimeText';
import { DetailGrid } from '../../components/common/DetailGrid';
import { DetailSideSheet } from '../../components/common/DetailSideSheet';
import { EmptyState } from '../../components/common/EmptyState';
import { ErrorState } from '../../components/common/ErrorState';

import {
  AgentChannelsTab,
  AgentMcpTab,
  AgentSkillsTab,
  AgentUsersTab
} from './relation/AgentRelationTabs';
import { getAgent, listAudits, type AgentDetail, type AuditItem } from './services/agents';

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

function runtimeConfigValue(value: unknown): string {
  if (typeof value === 'string') {
    return value;
  }
  if (value === undefined) {
    return '';
  }
  try {
    return JSON.stringify(value, null, 2) ?? String(value);
  } catch {
    return String(value);
  }
}

function RuntimeConfigSection({ config }: { config: AgentDetail['runtime_config'] | undefined }) {
  const { t } = useTranslation();
  const entries = Object.entries(config ?? {});
  return (
    <>
      <div className="detail-section-title">{t('agent.detail.runtimeConfig')}</div>
      {entries.length === 0 ? (
        <EmptyState title={t('agent.detail.runtimeConfigEmpty')} />
      ) : (
        <DetailGrid
          items={entries.map(([key, value]) => ({
            label: key,
            value: (
              <span style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>
                {runtimeConfigValue(value)}
              </span>
            )
          }))}
        />
      )}
    </>
  );
}

export function AgentDetailSideSheet(props: AgentDetailSideSheetProps) {
  const { t } = useTranslation();
  const [detail, setDetail] = useState<AgentDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [activeTab, setActiveTab] = useState('basic');

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      setDetail(await getAgent(props.agentId));
      setFailed(false);
    } catch {
      setDetail(null);
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }, [props.agentId]);

  // 关系 Tab 自行分页/绑定；变更后只刷新详情计数与父级列表，不重拉关系全量。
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

  return (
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
            <RuntimeConfigSection config={detail.runtime_config} />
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
        <AgentChannelsTab
          agentId={props.agentId}
          active={activeTab === 'channels'}
          onChanged={handleRelationChanged}
        />
      </Tabs.TabPane>
    </DetailSideSheet>
  );
}
