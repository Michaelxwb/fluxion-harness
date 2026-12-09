import { Button, Tag } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useAuth } from '../../../auth/AuthContext';
import { ConfirmAction } from '../../../components/common/ConfirmAction';
import { CopyableText } from '../../../components/common/CopyableText';
import { DataTable } from '../../../components/common/DataTable';
import { DateTimeText } from '../../../components/common/DateTimeText';
import { EmptyState } from '../../../components/common/EmptyState';
import { ErrorState } from '../../../components/common/ErrorState';
import { PaginationFooter } from '../../../components/common/PaginationFooter';
import { actionColumn } from '../../../components/common/tableLayout';
import {
  listExternalPlatforms,
  type ExternalPlatformItem,
  type Page
} from '../../user-identity/services/users';
import { ChannelFormModal } from '../ChannelFormModal';
import {
  bindMcp,
  bindSkill,
  grantAgentUser,
  listAgentChannels,
  listAgentMcps,
  listAgentSkills,
  listAgentUsers,
  listAvailableAgentMcps,
  listAvailableAgentSkills,
  listAvailableAgentUsers,
  removeAgentChannel,
  revokeAgentUser,
  unbindMcp,
  unbindSkill,
  type AgentChannelItem,
  type AgentGrantItem,
  type AgentMcpItem,
  type AgentSkillItem
} from '../services/agents';

import {
  RemoteRelationPicker,
  type RemoteRelationOption
} from './RemoteRelationPicker';
import { usePagedRelation } from './usePagedRelation';

export interface AgentRelationTabProps {
  agentId: string;
  active: boolean;
  onChanged?(): void;
}

function optionPage<T>(
  result: Page<T>,
  toOption: (item: T) => RemoteRelationOption
): Page<RemoteRelationOption> {
  return { ...result, items: result.items.map(toOption) };
}

export function AgentSkillsTab(props: AgentRelationTabProps) {
  const { t } = useTranslation();
  const [pickerToken, setPickerToken] = useState(0);

  const loadPage = useCallback(
    (page: number, pageSize: number) =>
      listAgentSkills(props.agentId, { page, page_size: pageSize }),
    [props.agentId]
  );
  const relation = usePagedRelation<AgentSkillItem>(loadPage, { enabled: props.active });

  const loadCandidates = useCallback(
    async (input: { keyword: string; page: number; page_size: number }) => {
      const result = await listAvailableAgentSkills(props.agentId, {
        keyword: input.keyword || undefined,
        page: input.page,
        page_size: input.page_size
      });
      return optionPage(result, (skill) => ({
        value: skill.skill_id,
        label: `${skill.name}（${skill.key}）`
      }));
    },
    [props.agentId]
  );

  const mutate = async (): Promise<void> => {
    await relation.reload();
    setPickerToken((token) => token + 1);
    props.onChanged?.();
  };

  return (
    <div className="agent-relation-table">
      <RemoteRelationPicker
        testId="bind-skill-select"
        refreshToken={pickerToken}
        disabled={relation.loading || relation.failed}
        enabled={props.active}
        placeholder={t('agent.relation.pickPlaceholder')}
        loadPage={loadCandidates}
        onSelect={async (value) => {
          await bindSkill(props.agentId, value);
          await mutate();
        }}
      />
      {relation.failed ? (
        <ErrorState onRetry={() => void relation.reload()} />
      ) : (
        <>
          <DataTable<AgentSkillItem>
            rowKey="skill_id"
            size="small"
            columnGrowth={{ name: 0.5, key: 0.5 }}
            loading={relation.loading}
            pagination={false}
            dataSource={relation.items}
            empty={<EmptyState title={t('common.empty')} />}
            columns={[
              { title: t('agent.relation.name'), dataIndex: 'name', width: 220 },
              { title: t('agent.relation.key'), dataIndex: 'key', width: 220 },
              {
                title: t('agent.relation.version'),
                dataIndex: 'current_artifact_version',
                width: 110
              },
              {
                title: t('agent.relation.enabled'),
                dataIndex: 'enabled',
                width: 100,
                render: (value: boolean) => (
                  <Tag color={value ? 'green' : 'grey'}>
                    {t(`common.status.${value ? 'enabled' : 'disabled'}`)}
                  </Tag>
                )
              },
              {
                ...actionColumn(90),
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
          <PaginationFooter
            page={relation.page}
            pageSize={relation.pageSize}
            total={relation.total}
            onPageChange={relation.setPage}
            onPageSizeChange={relation.setPageSize}
          />
        </>
      )}
    </div>
  );
}

export function AgentMcpTab(props: AgentRelationTabProps) {
  const { t } = useTranslation();
  const [pickerToken, setPickerToken] = useState(0);

  const loadPage = useCallback(
    (page: number, pageSize: number) =>
      listAgentMcps(props.agentId, { page, page_size: pageSize }),
    [props.agentId]
  );
  const relation = usePagedRelation<AgentMcpItem>(loadPage, { enabled: props.active });

  const loadCandidates = useCallback(
    async (input: { keyword: string; page: number; page_size: number }) => {
      const result = await listAvailableAgentMcps(props.agentId, {
        keyword: input.keyword || undefined,
        page: input.page,
        page_size: input.page_size
      });
      return optionPage(result, (mcp) => ({
        value: mcp.mcp_id,
        label: `${mcp.name}（${mcp.key}）`
      }));
    },
    [props.agentId]
  );

  const mutate = async (): Promise<void> => {
    await relation.reload();
    setPickerToken((token) => token + 1);
    props.onChanged?.();
  };

  return (
    <div className="agent-relation-table">
      <RemoteRelationPicker
        testId="bind-mcp-select"
        refreshToken={pickerToken}
        disabled={relation.loading || relation.failed}
        enabled={props.active}
        placeholder={t('agent.relation.pickPlaceholder')}
        loadPage={loadCandidates}
        onSelect={async (value) => {
          await bindMcp(props.agentId, value);
          await mutate();
        }}
      />
      {relation.failed ? (
        <ErrorState onRetry={() => void relation.reload()} />
      ) : (
        <>
          <DataTable<AgentMcpItem>
            rowKey="mcp_server_id"
            size="small"
            columnGrowth={{ name: 0.5, key: 0.5 }}
            loading={relation.loading}
            pagination={false}
            dataSource={relation.items}
            empty={<EmptyState title={t('common.empty')} />}
            columns={[
              { title: t('agent.relation.name'), dataIndex: 'name', width: 220 },
              { title: t('agent.relation.key'), dataIndex: 'key', width: 220 },
              { title: t('agent.relation.toolCount'), dataIndex: 'tool_count', width: 80 },
              {
                title: t('agent.relation.enabled'),
                dataIndex: 'enabled',
                width: 100,
                render: (value: boolean) => (
                  <Tag color={value ? 'green' : 'grey'}>
                    {t(`common.status.${value ? 'enabled' : 'disabled'}`)}
                  </Tag>
                )
              },
              {
                ...actionColumn(90),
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
          <PaginationFooter
            page={relation.page}
            pageSize={relation.pageSize}
            total={relation.total}
            onPageChange={relation.setPage}
            onPageSizeChange={relation.setPageSize}
          />
        </>
      )}
    </div>
  );
}

export function AgentUsersTab(props: AgentRelationTabProps) {
  const { t } = useTranslation();
  const { account } = useAuth();
  const isAdmin = account?.role === 'ADMIN';
  const [pickerToken, setPickerToken] = useState(0);

  const loadPage = useCallback(
    (page: number, pageSize: number) =>
      listAgentUsers(props.agentId, { page, page_size: pageSize }),
    [props.agentId]
  );
  const relation = usePagedRelation<AgentGrantItem>(loadPage, { enabled: props.active });

  const loadCandidates = useCallback(
    async (input: { keyword: string; page: number; page_size: number }) => {
      const result = await listAvailableAgentUsers(props.agentId, {
        keyword: input.keyword || undefined,
        page: input.page,
        page_size: input.page_size
      });
      return optionPage(result, (user) => ({
        value: user.user_id,
        label: `${user.display_name}（${user.user_code}）`
      }));
    },
    [props.agentId]
  );

  const mutate = async (): Promise<void> => {
    await relation.reload();
    setPickerToken((token) => token + 1);
    props.onChanged?.();
  };

  return (
    <div className="agent-relation-table">
      {isAdmin ? (
        <RemoteRelationPicker
          testId="grant-user-select"
          refreshToken={pickerToken}
          disabled={relation.loading || relation.failed}
          enabled={props.active}
          placeholder={t('agent.relation.pickPlaceholder')}
          loadPage={loadCandidates}
          onSelect={async (value) => {
            await grantAgentUser(props.agentId, value);
            await mutate();
          }}
        />
      ) : null}
      {relation.failed ? (
        <ErrorState onRetry={() => void relation.reload()} />
      ) : (
        <>
          <DataTable<AgentGrantItem>
            rowKey="user_id"
            size="small"
            columnGrowth={{ user_code: 0.4, display_name: 0.6 }}
            loading={relation.loading}
            pagination={false}
            dataSource={relation.items}
            empty={<EmptyState title={t('common.empty')} />}
            columns={[
              { title: t('agent.relation.userCode'), dataIndex: 'user_code', width: 180 },
              { title: t('agent.relation.displayName'), dataIndex: 'display_name', width: 220 },
              {
                title: t('agent.relation.grantedAt'),
                dataIndex: 'granted_at',
                width: 170,
                render: (value: string) => <DateTimeText value={value} />
              },
              {
                ...actionColumn(110),
                title: t('agent.columns.actions'),
                render: (_: unknown, record: AgentGrantItem) =>
                  isAdmin ? (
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
          <PaginationFooter
            page={relation.page}
            pageSize={relation.pageSize}
            total={relation.total}
            onPageChange={relation.setPage}
            onPageSizeChange={relation.setPageSize}
          />
        </>
      )}
    </div>
  );
}

export function AgentChannelsTab(props: AgentRelationTabProps) {
  const { t } = useTranslation();
  const [formVisible, setFormVisible] = useState(false);
  const [editing, setEditing] = useState<AgentChannelItem | null>(null);
  // null = 尚未加载；失败时退化为内置通道，不阻断列表。
  const [externalPlatforms, setExternalPlatforms] = useState<ExternalPlatformItem[] | null>(null);

  const loadPage = useCallback(
    (page: number, pageSize: number) =>
      listAgentChannels(props.agentId, { page, page_size: pageSize }),
    [props.agentId]
  );
  const relation = usePagedRelation<AgentChannelItem>(loadPage, { enabled: props.active });

  useEffect(() => {
    if (!props.active || externalPlatforms !== null) {
      return;
    }
    let cancelled = false;
    listExternalPlatforms()
      .then((platforms) => {
        if (!cancelled) {
          setExternalPlatforms(platforms);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setExternalPlatforms([]);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [props.active, externalPlatforms]);

  const mutate = async (): Promise<void> => {
    await relation.reload();
    props.onChanged?.();
  };

  // 通道展示名：本地通道走 i18n；外部平台优先用 Secret 配置的 display_name。
  const channelLabelOf = (value: string): string => {
    const match = externalPlatforms?.find((p) => p.channel === value);
    const label = match?.display_name?.trim();
    if (label) return label;
    if (value === 'WEBCHAT') return t('agent.channel.channelWebchat');
    if (value === 'MSSWWEB') return t('agent.channel.channelMsswweb');
    if (value === 'WECOM') return t('agent.channel.channelWecom');
    return value;
  };
  const externalChannelOptions = (externalPlatforms ?? [])
    .filter((platform) => platform.channel)
    .map((platform) => ({
      channel: platform.channel,
      label: platform.display_name || platform.channel
    }));

  return (
    <div className="agent-relation-table">
      <Button
        theme="solid"
        data-testid="create-channel"
        style={{ marginBottom: 12 }}
        onClick={() => {
          setEditing(null);
          setFormVisible(true);
        }}
      >
        {t('agent.channel.create')}
      </Button>
      {relation.failed ? (
        <ErrorState onRetry={() => void relation.reload()} />
      ) : (
        <>
          <DataTable<AgentChannelItem>
            rowKey="channel_account_id"
            size="small"
            columnGrowth={{ name: 0.3, bot_id: 0.4, channel_account_id: 0.3 }}
            loading={relation.loading}
            pagination={false}
            dataSource={relation.items}
            empty={
              <EmptyState
                title={t('common.empty')}
                description={t('agent.relation.noChannels')}
              />
            }
            columns={[
              { title: t('agent.relation.channelName'), dataIndex: 'name', width: 130 },
              { title: t('agent.relation.botId'), dataIndex: 'bot_id', width: 180 },
              {
                title: t('agent.relation.channel'),
                dataIndex: 'channel',
                width: 90,
                render: (value: string) => channelLabelOf(value)
              },
              {
                title: t('agent.relation.chatLink'),
                dataIndex: 'channel_account_id',
                width: 170,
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
                width: 70,
                render: (value: boolean, record: AgentChannelItem) =>
                  record.channel === 'WEBCHAT' ? (
                    '-'
                  ) : (
                    <Tag color={value ? 'green' : 'grey'}>
                      {t(value ? 'agent.channel.secretConfigured' : 'agent.channel.secretMissing')}
                    </Tag>
                  )
              },
              {
                title: t('agent.relation.enabled'),
                dataIndex: 'enabled',
                width: 80,
                render: (value: boolean) => (
                  <Tag color={value ? 'green' : 'grey'}>
                    {t(`common.status.${value ? 'enabled' : 'disabled'}`)}
                  </Tag>
                )
              },
              {
                ...actionColumn(130),
                title: t('agent.columns.actions'),
                render: (_: unknown, record: AgentChannelItem) => (
                  <>
                    <Button
                      theme="borderless"
                      onClick={() => {
                        setEditing(record);
                        setFormVisible(true);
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
          <PaginationFooter
            page={relation.page}
            pageSize={relation.pageSize}
            total={relation.total}
            onPageChange={relation.setPage}
            onPageSizeChange={relation.setPageSize}
          />
        </>
      )}
      <ChannelFormModal
        visible={formVisible}
        agentId={props.agentId}
        channel={editing}
        externalChannels={externalChannelOptions}
        onCancel={() => {
          setFormVisible(false);
          setEditing(null);
        }}
        onSaved={() => {
          setFormVisible(false);
          setEditing(null);
          void mutate();
        }}
      />
    </div>
  );
}
