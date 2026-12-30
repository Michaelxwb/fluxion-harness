import { Banner, Spin, Tabs } from '@douyinfe/semi-ui';
import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useAuth } from '../../auth/AuthContext';
import { DateTimeText } from '../../components/common/DateTimeText';
import { DetailGrid } from '../../components/common/DetailGrid';
import { DetailSideSheet } from '../../components/common/DetailSideSheet';
import { EmptyState } from '../../components/common/EmptyState';
import { ErrorState } from '../../components/common/ErrorState';
import { getMcpServer, type McpServerDetail, type McpServerListItem } from './services/mcpServers';
import { summarizeAuthMode } from './authPayload';
import { McpAgentTable } from './McpAgentTable';
import { McpSelectedUserTable } from './SelectedUserTable';
import { McpToolTable } from './McpToolTable';

export interface McpDetailSideSheetProps {
  server: McpServerListItem | null;
  onCancel(): void;
  reloadKey?: number;
  onMutated?(): void;
}

export function McpDetailSideSheet(props: McpDetailSideSheetProps) {
  const { account } = useAuth();
  if (!account || !props.server) return null;
  const identity = `${account.id}:${account.role}:${props.server.mcp_id}`;
  return <McpDetails key={identity} {...props} server={props.server} />;
}

type ActiveServer = McpDetailSideSheetProps & { server: McpServerListItem };

function useServerDetail(id: string, reloadKey?: number) {
  const [detail, setDetail] = useState<McpServerDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const requestSeq = useRef(0);

  const reload = useCallback(async () => {
    const current = ++requestSeq.current;
    setLoading(true);
    try {
      const loaded = await getMcpServer(id);
      if (current !== requestSeq.current) return;
      if (loaded.mcp_id !== id) throw new Error('MCP identity mismatch');
      setDetail(loaded);
      setFailed(false);
    } catch {
      if (current === requestSeq.current) {
        setDetail(null);
        setFailed(true);
      }
    } finally {
      if (current === requestSeq.current) {
        setLoading(false);
      }
    }
  }, [id]);
  useLayoutEffect(() => {
    void reload();
    return () => { requestSeq.current++; };
  }, [reload, reloadKey]);
  return { loading, failed, detail, reload };
}

function ServerFields({ detail }: { detail: McpServerDetail }) {
  const { t } = useTranslation();
  const authSummary = summarizeAuthMode(
    detail?.auth_config,
    detail?.auth_secret_configured ?? false
  );
  const authModeText = authSummary.mode === 'headers'
    ? t('mcp.detail.authModeHeaders', { count: authSummary.headerCount })
    : t(authSummary.mode === 'bearer' ? 'mcp.detail.authModeBearer' : 'mcp.detail.authModeNone');
  return (
    <DetailGrid
      items={[
        { label: t('mcp.form.key'), value: detail.key },
        { label: t('mcp.form.name'), value: detail.name },
        { label: t('mcp.form.transport'), value: detail.transport },
        { label: t('mcp.form.endpoint'), value: detail.endpoint },
        { label: t('mcp.detail.authMode'), value: authModeText },
        {
          label: t('mcp.columns.connectionStatus'),
          value: t(`mcp.connection.${detail.connection_status}`)
        },
        { label: t('mcp.columns.toolCount'), value: detail.tool_count },
        { label: t('mcp.detail.catalogRevision'), value: detail.tool_catalog_revision },
        { label: t('mcp.detail.catalogHash'), value: detail.tool_catalog_hash ?? '-' },
        {
          fullWidth: true, label: t('mcp.detail.lastDiscoveryError'),
          value: detail.last_discovery_error ?? '-'
        },
        {
          label: t('mcp.columns.userScope'),
          value: t(`mcp.scope.${detail.user_scope.toLowerCase()}`)
        },
        {
          label: t('mcp.columns.enabled'),
          value: t(`common.status.${detail.enabled ? 'enabled' : 'disabled'}`)
        },
        {
          label: t('mcp.detail.authConfigured'),
          value: t(detail.auth_secret_configured ? 'mcp.authConfigured' : 'mcp.authMissing')
        },
        { label: t('mcp.columns.usingAgentCount'), value: detail.using_agent_count },
        { label: t('mcp.columns.selectedUserCount'), value: detail.selected_user_count },
        {
          label: t('mcp.columns.lastDiscoveredAt'),
          value: detail.last_discovered_at ? <DateTimeText value={detail.last_discovered_at} /> : '-'
        }
      ]}
    />
  );
}

function McpDetails(props: ActiveServer) {
  const { t } = useTranslation();
  const [activeTab, setActiveTab] = useState('basic');
  const { loading, failed, detail, reload } = useServerDetail(props.server.mcp_id, props.reloadKey);
  const error = failed && <ErrorState onRetry={() => void reload()} />;
  const placeholder = error || <Spin />;
  return (
    <DetailSideSheet visible title={props.server.name} subtitle={props.server.key}
      activeTab={activeTab} onTabChange={setActiveTab} onCancel={props.onCancel}>
      <Tabs.TabPane itemKey="basic" tab={t('mcp.detail.tabs.basic')}>
        {error || (loading ? <Spin /> : !detail ? <EmptyState title={t('common.empty')} /> : (
          <>
            <Banner type={detail.connection_status === 'AVAILABLE' ? 'info' : 'warning'}
              closeIcon={null} description={t(`mcp.connection.${detail.connection_status}`)} />
            <div className="detail-section-title">{t('mcp.detail.tabs.basic')}</div>
            <ServerFields detail={detail} />
          </>
        ))}
      </Tabs.TabPane>
      <Tabs.TabPane itemKey="tools" tab={t('mcp.detail.tabs.tools')}>
        <div className="detail-section-title">{t('mcp.detail.tabs.tools')}</div>
        {detail ? <McpToolTable serverId={detail.mcp_id} reloadKey={props.reloadKey ?? 0} /> : placeholder}
      </Tabs.TabPane>
      <Tabs.TabPane itemKey="agents" tab={t('mcp.detail.tabs.agents')}>
        <div className="detail-section-title">{t('mcp.detail.tabs.agents')}</div>
        {detail ? <McpAgentTable serverId={detail.mcp_id} /> : placeholder}
      </Tabs.TabPane>
      <Tabs.TabPane itemKey="users" tab={t('mcp.detail.tabs.users')}>
        <div className="detail-section-title">{t('mcp.detail.tabs.users')}</div>
        {detail ? (
          <McpSelectedUserTable serverId={detail.mcp_id} userScope={detail.user_scope}
            onChanged={() => { void reload(); props.onMutated?.(); }} />
        ) : placeholder}
      </Tabs.TabPane>
    </DetailSideSheet>
  );
}
