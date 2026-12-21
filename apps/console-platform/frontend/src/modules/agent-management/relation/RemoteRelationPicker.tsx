import { Button, Select } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import type { Page } from '../../user-identity/services/users';

export interface RemoteRelationOption {
  value: string;
  label: string;
}

export interface RemoteRelationPickerProps {
  loadPage(input: {
    keyword: string;
    page: number;
    page_size: number;
  }): Promise<Page<RemoteRelationOption>>;
  onSelect(value: string): Promise<void>;
  refreshToken: number;
  disabled: boolean;
  testId: string;
  placeholder: string;
  enabled?: boolean;
  pageSize?: number;
}

const SEARCH_DEBOUNCE_MS = 300;

/**
 * 未绑定关系下拉：服务端过滤（已绑定对象不会出现）、关键字远程搜索、默认 15 条。
 * 绑定成功后立即移除该候选；失败清空选择并重新拉取候选，Toast 由 ApiClient 展示。
 */
export function RemoteRelationPicker(props: RemoteRelationPickerProps) {
  const { t } = useTranslation();
  const enabled = props.enabled ?? true;
  const pageSize = props.pageSize ?? 15;
  const [options, setOptions] = useState<RemoteRelationOption[]>([]);
  const [total, setTotal] = useState(0);
  const [search, setSearch] = useState('');
  const [keyword, setKeyword] = useState('');
  const [picked, setPicked] = useState<RemoteRelationOption | undefined>(undefined);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const [reloadToken, setReloadToken] = useState(0);
  const requestSeq = useRef(0);
  const loadPageRef = useRef(props.loadPage);
  loadPageRef.current = props.loadPage;

  useEffect(() => {
    const timer = setTimeout(() => setKeyword(search.trim()), SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [search]);

  useEffect(() => {
    if (!enabled) {
      return;
    }
    const current = ++requestSeq.current;
    setLoading(true);
    setFailed(false);
    loadPageRef
      .current({ keyword, page: 1, page_size: pageSize })
      .then((result) => {
        if (current !== requestSeq.current) {
          return;
        }
        setOptions(result.items);
        setTotal(result.total);
      })
      .catch(() => {
        if (current !== requestSeq.current) {
          return;
        }
        setOptions([]);
        setTotal(0);
        setFailed(true);
      })
      .finally(() => {
        if (current === requestSeq.current) {
          setLoading(false);
        }
      });
    return () => {
      requestSeq.current += 1;
    };
  }, [enabled, keyword, pageSize, props.refreshToken, reloadToken]);

  const add = async (): Promise<void> => {
    if (!picked || props.disabled || failed) {
      return;
    }
    const value = picked.value;
    setBusy(true);
    try {
      await props.onSelect(value);
      setOptions((current) => current.filter((option) => option.value !== value));
      setTotal((current) => Math.max(0, current - 1));
    } catch {
      // 绑定目标可能已失效，重新查询前不允许再次提交。
      setOptions([]);
      setTotal(0);
      setReloadToken((token) => token + 1);
    } finally {
      setPicked(undefined);
      setSearch('');
      setKeyword('');
      setBusy(false);
    }
  };

  const optionList =
    total > pageSize
      ? [
          ...options,
          {
            value: '__more__',
            label: t('agent.relation.moreHint', { total }),
            disabled: true
          }
        ]
      : options;

  return (
    <div className="detail-toolbar">
      <Select<RemoteRelationOption>
        data-testid={props.testId}
        style={{ width: 300, maxWidth: '100%' }}
        showClear
        remote
        filter
        loading={loading || busy}
        placeholder={
          failed ? t('agent.relation.optionsFailed') : props.placeholder
        }
        optionList={optionList}
        emptyContent={t('agent.relation.noOptions')}
        disabled={props.disabled || failed || busy}
        onChangeWithObject
        value={picked}
        onSearch={(value) => setSearch(value)}
        onChange={(option) => setPicked(Array.isArray(option) ? undefined : option)}
      />
      <Button
        theme="solid"
        loading={busy}
        disabled={props.disabled || failed || busy || !picked}
        onClick={() => void add()}
      >
        {t('agent.relation.add')}
      </Button>
    </div>
  );
}
