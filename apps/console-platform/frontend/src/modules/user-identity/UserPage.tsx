import { actionColumn } from '../../components/common/tableLayout';
import { Button, Input, Select } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { ListActionButton } from '../../components/common/ListActionButton';
import { DateTimeText } from '../../components/common/DateTimeText';
import { PageHeader, PageSection } from '../../components/common/ConsolePage';
import { EmptyState } from '../../components/common/EmptyState';
import { EntityLink } from '../../components/common/EntityLink';
import { ErrorState } from '../../components/common/ErrorState';
import { ModuleToolbar } from '../../components/common/ModuleToolbar';
import { RemoteTable } from '../../components/common/RemoteTable';
import { TableText } from '../../components/common/TableText';
import { StatusTag } from '../../components/common/StatusTag';
import { Tips } from '../../components/common/Tips';
import { UserDetailTabs } from './UserDetailTabs';
import { UserFormModal } from './UserFormModal';
import { getUser, listUsers, type UserBasic, type UserDetail, type UserListItem } from './services/users';

const DEFAULT_PARAMS = { page: 1, page_size: 15, keyword: '', status: '' };
const EMPTY_FILTERS = { keyword: '', status: '' };

export function UserPage() {
  const { t } = useTranslation();
  const [params, setParams] = useState(DEFAULT_PARAMS);
  const [filters, setFilters] = useState(EMPTY_FILTERS);
  const [items, setItems] = useState<UserListItem[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [detail, setDetail] = useState<UserDetail | null>(null);
  const [formVisible, setFormVisible] = useState(false);
  const [formUser, setFormUser] = useState<UserDetail | null>(null);
  const requestSeq = useRef(0);

  const reload = useCallback(async () => {
    const seq = ++requestSeq.current;
    setLoading(true);
    setFailed(false);
    try {
      const page = await listUsers({
        page: params.page,
        page_size: params.page_size,
        keyword: params.keyword || undefined,
        status: params.status || undefined
      });
      if (seq !== requestSeq.current) {
        return;
      }
      setItems(page.items);
      setTotal(page.total);
    } catch {
      if (seq !== requestSeq.current) {
        return;
      }
      setFailed(true);
      setItems([]);
      setTotal(0);
    } finally {
      if (seq === requestSeq.current) {
        setLoading(false);
      }
    }
  }, [params]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const applyFilters = (): void => {
    setParams((prev) => ({ ...prev, keyword: filters.keyword, status: filters.status, page: 1 }));
  };

  /** 下拉类筛选：选中即生效。只提交本字段的补丁，不带上尚未回车的 keyword 草稿。 */
  const applyFilter = (patch: Partial<typeof EMPTY_FILTERS>): void => {
    setFilters((prev) => ({ ...prev, ...patch }));
    setParams((prev) => ({ ...prev, ...patch, page: 1 }));
  };

  const resetFilters = (): void => {
    setFilters(EMPTY_FILTERS);
    setParams(DEFAULT_PARAMS);
  };

  /** 刷新前提交最新筛选（含未回车的 keyword 草稿）；条件未变则按当前页重取。 */
  const refreshList = (): void => {
    if (filters.keyword !== params.keyword || filters.status !== params.status) {
      applyFilters();
      return;
    }
    void reload();
  };

  const openDetail = async (id: string): Promise<void> => {
    try {
      setDetail(await getUser(id));
    } catch {
      Tips.error(t('common.loadFailed'));
    }
  };

  const openEdit = async (id: string): Promise<void> => {
    try {
      setFormUser(await getUser(id));
      setFormVisible(true);
    } catch {
      Tips.error(t('common.loadFailed'));
    }
  };

  const onSaved = async (saved: UserBasic): Promise<void> => {
    setFormVisible(false);
    setFormUser(null);
    if (detail?.id === saved.id) {
      setDetail(await getUser(saved.id));
    }
    await reload();
  };

  return (
    <>
      <PageHeader title={t('user.title')} description={t('user.subtitle')} />
      <PageSection>
      <ModuleToolbar
        actions={
          <Button
            theme="solid"
            data-testid="create-user"
            onClick={() => {
              setFormUser(null);
              setFormVisible(true);
            }}
          >
            {t('user.add')}
          </Button>
        }
        search={
          <>
            <Input
              value={filters.keyword}
              placeholder={t('user.searchPlaceholder')}
              style={{ width: 220 }}
              onChange={(value) => setFilters((prev) => ({ ...prev, keyword: value }))}
              onEnterPress={applyFilters}
            />
            <Select
              value={filters.status || undefined}
              style={{ width: 150 }}
              placeholder={t('user.columns.status')}
              showClear
              optionList={[
                { value: 'ACTIVE', label: t('common.status.enabled') },
                { value: 'DISABLED', label: t('common.status.disabled') }
              ]}
              onChange={(value) => applyFilter({ status: value ? String(value) : '' })}
            />
            <ListActionButton data-testid="reset-user" onClick={resetFilters} action="reset" />
            <ListActionButton onClick={refreshList} action="refresh" />
          </>
        }
      />
      {failed ? (
        <ErrorState onRetry={() => void reload()} />
      ) : (
        <RemoteTable<UserListItem>
          className="user-table app-table-fit app-table-nowrap"
          scroll={{ x: '100%' }}
          rowKey="id"
          loading={loading}
          columns={[
            {
              title: t('user.columns.displayName'),
              dataIndex: 'display_name',
              width: 'auto',
              ellipsis: true,
              render: (value: string, record: UserListItem) => (
                <EntityLink
                  testId={`user-link-${record.user_code}`}
                  onClick={() => void openDetail(record.id)}
                >
                  <TableText>{value}</TableText>
                </EntityLink>
              )
            },
            { title: t('user.columns.userCode'), dataIndex: 'user_code', width: 'auto', ellipsis: true },
            {
              title: t('user.columns.agentCount'),
              dataIndex: 'agent_grant_count',
              width: 112,
              render: (value: number) => <span className="count-cell">{value}</span>
            },
            {
              title: t('user.columns.credentialCount'),
              dataIndex: 'credential_count',
              width: 96,
              render: (value: number) => <span className="count-cell">{value}</span>
            },
            {
              title: t('user.columns.identityCount'),
              dataIndex: 'identity_count',
              width: 104,
              render: (value: number) => <span className="count-cell">{value}</span>
            },
            {
              title: t('user.columns.memoryCount'),
              dataIndex: 'memory_count',
              width: 96,
              render: (value: number) => <span className="count-cell">{value}</span>
            },
            {
              title: t('user.columns.status'),
              dataIndex: 'status',
              width: 92,
              render: (value: string) => (
                <StatusTag
                  status={value}
                  options={{
                    ACTIVE: { color: 'green', label: t('common.status.enabled') },
                    DISABLED: { color: 'grey', label: t('common.status.disabled') }
                  }}
                />
              )
            },
            {
              title: t('user.columns.updateTime'),
              dataIndex: 'update_time',
              width: 176,
              render: (value: string) => <DateTimeText value={value} />
            },
            {
              ...actionColumn(80),
              title: t('user.columns.actions'),
              render: (_: unknown, record: UserListItem) => (
                <Button theme="borderless" data-testid={`edit-user-${record.user_code}`} onClick={() => void openEdit(record.id)}>
                  {t('user.detail.edit')}
                </Button>
              )
            }
          ]}
          dataSource={items}
          page={params.page}
          pageSize={params.page_size}
          total={total}
          onPageChange={(page) => setParams((prev) => ({ ...prev, page }))}
          onPageSizeChange={(page_size) => setParams((prev) => ({ ...prev, page: 1, page_size }))}
          empty={<EmptyState title={t('common.empty')} description={t('common.emptyHint')} />}
        />
      )}
      <UserFormModal
        visible={formVisible}
        user={formUser}
        onCancel={() => {
          setFormVisible(false);
          setFormUser(null);
        }}
        onSaved={(saved) => void onSaved(saved)}
      />
      {detail ? (
        <UserDetailTabs
          user={detail}
          visible
          onCancel={() => setDetail(null)}
          onUserMutated={() => void openDetail(detail.id)}
        />
      ) : null}
      </PageSection>
    </>
  );
}
