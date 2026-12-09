import { Tag } from '@douyinfe/semi-ui';
import { useCallback, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { ConfirmAction } from '../../../components/common/ConfirmAction';
import { DataTable } from '../../../components/common/DataTable';
import { EmptyState } from '../../../components/common/EmptyState';
import { ErrorState } from '../../../components/common/ErrorState';
import { PaginationFooter } from '../../../components/common/PaginationFooter';
import { actionColumn } from '../../../components/common/tableLayout';
import {
  bindSkill,
  listAgentSkills,
  listAvailableAgentSkills,
  unbindSkill,
  type AgentSkillItem
} from '../services/agents';

import { RemoteRelationPicker } from './RemoteRelationPicker';
import { usePagedRelation } from './usePagedRelation';

export interface AgentRelationTabProps {
  agentId: string;
  active: boolean;
  onChanged?(): void;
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
      return {
        ...result,
        items: result.items.map((skill) => ({
          value: skill.skill_id,
          label: `${skill.name}（${skill.key}）`
        }))
      };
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
