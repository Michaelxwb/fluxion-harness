import { Tag } from '@douyinfe/semi-ui';
import { useCallback, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useAuth } from '../../../auth/AuthContext';
import { ConfirmAction } from '../../../components/common/ConfirmAction';
import { DataTable } from '../../../components/common/DataTable';
import { DateTimeText } from '../../../components/common/DateTimeText';
import { EmptyState } from '../../../components/common/EmptyState';
import { ErrorState } from '../../../components/common/ErrorState';
import { PaginationFooter } from '../../../components/common/PaginationFooter';
import { actionColumn } from '../../../components/common/tableLayout';
import type { Page } from '../../user-identity/services/users';
import {
  bindMcp,
  bindSkill,
  grantAgentUser,
  listAgentMcps,
  listAgentSkills,
  listAgentUsers,
  listAvailableAgentMcps,
  listAvailableAgentSkills,
  listAvailableAgentUsers,
  revokeAgentUser,
  unbindMcp,
  unbindSkill,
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
    <>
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
            loading={relation.loading}
            pagination={false}
            dataSource={relation.items}
            empty={<EmptyState title={t('common.empty')} />}
            columns={[
              { title: t('agent.relation.name'), dataIndex: 'name' },
              { title: t('agent.relation.key'), dataIndex: 'key' },
              { title: t('agent.relation.version'), dataIndex: 'current_artifact_version' },
              {
                title: t('agent.relation.enabled'),
                dataIndex: 'enabled',
                render: (value: boolean) => (
                  <Tag color={value ? 'green' : 'grey'}>
                    {t(`common.status.${value ? 'enabled' : 'disabled'}`)}
                  </Tag>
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
          <PaginationFooter
            page={relation.page}
            pageSize={relation.pageSize}
            total={relation.total}
            onPageChange={relation.setPage}
            onPageSizeChange={relation.setPageSize}
          />
        </>
      )}
    </>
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
    <>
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
            loading={relation.loading}
            pagination={false}
            dataSource={relation.items}
            empty={<EmptyState title={t('common.empty')} />}
            columns={[
              { title: t('agent.relation.name'), dataIndex: 'name' },
              { title: t('agent.relation.key'), dataIndex: 'key' },
              { title: t('agent.relation.toolCount'), dataIndex: 'tool_count' },
              {
                title: t('agent.relation.enabled'),
                dataIndex: 'enabled',
                render: (value: boolean) => (
                  <Tag color={value ? 'green' : 'grey'}>
                    {t(`common.status.${value ? 'enabled' : 'disabled'}`)}
                  </Tag>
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
          <PaginationFooter
            page={relation.page}
            pageSize={relation.pageSize}
            total={relation.total}
            onPageChange={relation.setPage}
            onPageSizeChange={relation.setPageSize}
          />
        </>
      )}
    </>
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
    <>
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
            loading={relation.loading}
            pagination={false}
            dataSource={relation.items}
            empty={<EmptyState title={t('common.empty')} />}
            columns={[
              { title: t('agent.relation.userCode'), dataIndex: 'user_code' },
              { title: t('agent.relation.displayName'), dataIndex: 'display_name' },
              {
                title: t('agent.relation.grantedAt'),
                dataIndex: 'granted_at',
                render: (value: string) => <DateTimeText value={value} />
              },
              {
                ...actionColumn(),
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
    </>
  );
}
