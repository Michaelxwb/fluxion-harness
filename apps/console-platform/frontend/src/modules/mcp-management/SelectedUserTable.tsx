import { Banner, Button, Select } from '@douyinfe/semi-ui';
import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { apiErrorBody, UNAUTHORIZED_STATUS } from '../../api/client';
import { useAuth } from '../../auth/AuthContext';
import { ConfirmAction } from '../../components/common/ConfirmAction';
import { DataTable } from '../../components/common/DataTable';
import { DateTimeText } from '../../components/common/DateTimeText';
import { EmptyState } from '../../components/common/EmptyState';
import { ErrorState } from '../../components/common/ErrorState';
import { PaginationFooter } from '../../components/common/PaginationFooter';
import { actionColumn } from '../../components/common/tableLayout';
import { Tips } from '../../components/common/Tips';
import { listUsers } from '../user-identity/services/users';
import { addSelectedUser, listSelectedUsers, removeSelectedUser, type McpGrantItem } from './services/mcpServers';

export interface McpSelectedUserTableProps {
  serverId: string;
  userScope: 'ALL' | 'SELECTED';
  onChanged?(): void;
}

const PAGE_SIZE = 15;
const CANDIDATE_PAGE_SIZE = 15;

export function McpSelectedUserTable(props: McpSelectedUserTableProps) {
  const { t } = useTranslation();
  const { account } = useAuth();
  if (!account) return null;
  if (props.userScope === 'ALL') return <Banner type="info" closeIcon={null} description={t('mcp.users.allScopeHint')} />;
  const isAdmin = account.role === 'ADMIN';
  return <Grants key={`${account.id}:${props.serverId}:${isAdmin}`} {...props} isAdmin={isAdmin} />;
}

function reportError(error: unknown, fallback: string) {
  const response = (error as { response?: { status?: number; data?: unknown } } | null)?.response;
  if (response?.status === UNAUTHORIZED_STATUS) return;
  // 网络异常的顶层 code 并非业务拒绝。只显示服务端返回的业务错误消息。
  const body = apiErrorBody(response ? response.data : error instanceof Error ? null : error);
  const rejected = typeof body?.code === 'string' && body.code !== '0' && typeof body.msg === 'string';
  Tips.error((rejected && body.msg.trim()) || fallback);
}

function useGrantPage(id: string) {
  const [items, setItems] = useState<McpGrantItem[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const requestSeq = useRef(0);
  const active = useRef(false);
  const page = useRef(1);
  const reload = useCallback(async (target = page.current) => {
    if (!active.current) return;
    const current = ++requestSeq.current;
    if (page.current !== target) setItems([]);
    page.current = target;
    setLoading(true);
    try {
      const result = await listSelectedUsers(id, { page: target, page_size: PAGE_SIZE });
      if (current !== requestSeq.current) return;
      setItems(result.items);
      setTotal(result.total);
      setFailed(false);
    } catch {
      if (current === requestSeq.current) setFailed(true);
    } finally {
      if (current === requestSeq.current) setLoading(false);
    }
  }, [id]);
  useLayoutEffect(() => {
    active.current = true;
    void reload();
    return () => { active.current = false; requestSeq.current++; };
  }, [reload]);
  return { items, page: page.current, total, loading, failed, reload };
}

function useCandidates(enabled: boolean) {
  const { t } = useTranslation();
  const [options, setOptions] = useState<Array<{ value: string; label: string }>>([]);
  const searchSeq = useRef(0);
  const active = useRef(false);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  const load = async (keyword: string, seq: number) => {
    const params = { page: 1, page_size: CANDIDATE_PAGE_SIZE, keyword: keyword || undefined };
    try {
      const result = await listUsers(params, { errorTip: 'never' });
      if (seq !== searchSeq.current) return;
      setOptions(result.items.map(user => ({
        value: user.id, label: `${user.display_name}（${user.user_code}）`
      })));
    } catch (error) {
      if (seq !== searchSeq.current) return;
      setOptions([]);
      reportError(error, t('common.grantCandidatesFailed'));
    }
  };
  useLayoutEffect(() => {
    if (!enabled) return;
    active.current = true;
    void load('', ++searchSeq.current);
    return () => {
      active.current = false;
      searchSeq.current++;
      clearTimeout(timer.current);
    };
  }, [enabled]);
  const search = (keyword: string) => {
    if (!active.current) return;
    const seq = ++searchSeq.current;
    clearTimeout(timer.current);
    setOptions([]);
    timer.current = setTimeout(() => void load(keyword, seq), 300);
  };
  return { options, search };
}

type GrantProps = McpSelectedUserTableProps & { isAdmin: boolean };
type Operation = 'add' | 'remove';

function useGrantSubmission(props: GrantProps, list: ReturnType<typeof useGrantPage>) {
  const { t } = useTranslation();
  const [selected, select] = useState<string>();
  const [adding, setAdding] = useState(false);
  const pending = useRef(false);
  const live = useRef<{ selected?: string; items: McpGrantItem[]; notify(): void } | null>(null);
  // 换资源、账号、权限、范围或关闭都会卸载当前实例，旧确认框也只能访问它自己的引用。
  useLayoutEffect(() => {
    live.current = { selected, items: list.items, notify: () => props.onChanged?.() };
    return () => { live.current = null; };
  });
  const submit = async (op: Operation, id?: string) => {
    const current = live.current;
    if (!current || !props.isAdmin || props.userScope !== 'SELECTED' || !id || pending.current) return;
    if (op === 'add' ? current.selected !== id : !current.items.some(item => item.user_id === id)) return;
    pending.current = true;
    setAdding(op === 'add');
    try {
      try {
        const write = op === 'add' ? addSelectedUser : removeSelectedUser;
        await write(props.serverId, id);
      } catch (error) {
        if (live.current) reportError(error, t('common.grantUnconfirmed'));
        return;
      }
      if (!live.current) return;
      if (op === 'add') select(value => value === id ? undefined : value);
      await list.reload();
      live.current?.notify();
    } finally {
      pending.current = false;
      if (live.current) setAdding(false);
    }
  };
  return { selected, select, adding, submit };
}

function Grants(props: GrantProps) {
  const { t } = useTranslation();
  const list = useGrantPage(props.serverId);
  const { options, search } = useCandidates(props.isAdmin);
  const { selected, select, adding, submit } = useGrantSubmission(props, list);
  return (
    <>
      {props.isAdmin && (
        <div style={{ display: 'flex', gap: 8, marginBottom: 12 }}>
          <Select data-testid="mcp-grant-user-select" style={{ width: 280 }} showClear remote filter
            placeholder={t('mcp.users.pickPlaceholder')} optionList={options} value={selected}
            onSearch={search} onChange={value => select(value ? String(value) : undefined)} />
          <Button theme="solid" loading={adding} data-testid="mcp-add-selected-user"
            onClick={() => void submit('add', selected)}>
            {t('mcp.users.add')}
          </Button>
        </div>
      )}
      {list.failed ? <ErrorState onRetry={() => void list.reload()} /> : (
        <div data-testid="mcp-selected-users">
          <DataTable<McpGrantItem>
            rowKey="user_id" loading={list.loading} pagination={false} dataSource={list.items}
            empty={<EmptyState title={t('common.empty')} description={t('mcp.users.emptyHint')} />}
            columns={[
              { title: t('mcp.users.userCode'), dataIndex: 'user_code' },
              { title: t('mcp.users.displayName'), dataIndex: 'display_name' },
              {
                title: t('mcp.users.grantedAt'), dataIndex: 'create_time',
                render: (value: string) => <DateTimeText value={value} />
              },
              ...(props.isAdmin ? [{
                ...actionColumn(), title: t('mcp.columns.actions'),
                render: (_: unknown, record: McpGrantItem) => (
                  <ConfirmAction title={t('mcp.users.confirmRemove')}
                    onConfirm={() => void submit('remove', record.user_id)}>
                    {t('mcp.users.remove')}
                  </ConfirmAction>
                )
              }] : [])
            ]}
          />
          <PaginationFooter page={list.page} pageSize={PAGE_SIZE} total={list.total}
            onPageChange={page => void list.reload(page)} />
        </div>
      )}
    </>
  );
}
