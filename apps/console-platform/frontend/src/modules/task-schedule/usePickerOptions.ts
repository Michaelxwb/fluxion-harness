import { useEffect, useMemo, useRef, useState, type ReactNode, type UIEvent } from 'react';
import { useTranslation } from 'react-i18next';

import type { Page, PageParams } from '../user-identity/services/users';

type Entity = { id: string } & ({ name: string; key: string } | { display_name: string; user_code: string });
type Option = { value: string; label: string };
type Loader = (query: PageParams & { keyword?: string }) => Promise<Page<Entity>>;
type PickerState = { optionList: Option[]; loading: boolean; failed: boolean };
const EMPTY: PickerState = { optionList: [], loading: false, failed: false };

const PAGE_SIZE = 20;
const SEARCH_DELAY = 300;

function optionOf(item: Entity): Option {
  const label = 'user_code' in item
    ? `${item.display_name} (${item.user_code})`
    : `${item.name} (${item.key})`;
  return { value: item.id, label };
}

function start(keyword: string) {
  return { keyword, page: 0, busy: false, more: true, failed: false, items: new Map<string, Option>() };
}

async function fetchPage(load: Loader, query: ReturnType<typeof start>) {
  query.busy = true;
  try {
    const page = await load({ page: query.page + 1, page_size: PAGE_SIZE, keyword: query.keyword || undefined });
    for (const item of page.items) query.items.set(item.id, optionOf(item));
    query.page = page.page;
    query.more = page.items.length > 0 && page.page * page.page_size < page.total;
    query.failed = false;
  } catch {
    // 保留已成功的页。下拉内显示错误，再次展开或滚动重试失败页。
    query.failed = true;
  } finally {
    query.busy = false;
  }
}

/** 每次换词替换查询对象。翻页单飞，旧查询的响应不能写入新候选。 */
export function createPicker(load: Loader, publish: (state: PickerState) => void) {
  let query = start('');
  let open = false;
  let timer: ReturnType<typeof setTimeout> | undefined;

  async function next() {
    const current = query;
    if (!open || current.busy || !current.more || timer !== undefined) return;
    if (!current.page) publish({ ...EMPTY, loading: true });
    await fetchPage(load, current);
    if (current !== query) return;
    publish({ optionList: [...current.items.values()], loading: false, failed: current.failed });
  }

  function onSearch(value: string) {
    const keyword = value.trim();
    if (!open || keyword === query.keyword) return;
    query = start(keyword);
    clearTimeout(timer);
    publish({ ...EMPTY, loading: true });
    timer = setTimeout(() => { timer = undefined; void next(); }, SEARCH_DELAY);
  }

  function onDropdownVisibleChange(visible: boolean) {
    open = visible;
    if (open) {
      if (!query.page || query.failed) void next();
      return;
    }
    clearTimeout(timer);
    if (query.keyword || query.busy || timer !== undefined) {
      query = start('');
      publish(EMPTY);
    }
    timer = undefined;
  }

  function onListScroll({ currentTarget }: UIEvent<HTMLDivElement>) {
    if (currentTarget.scrollTop + currentTarget.clientHeight >= currentTarget.scrollHeight - 1) void next();
  }
  return { onDropdownVisibleChange, onSearch, onListScroll };
}

export function usePickerOptions(load: Loader) {
  const loadRef = useRef(load);
  loadRef.current = load;
  const { t } = useTranslation();
  const [{ optionList, loading, failed }, publish] = useState(EMPTY);
  const [selected, setSelected] = useState<Option>();
  const picker = useMemo(() => createPicker(query => loadRef.current(query), publish), []);
  useEffect(() => () => picker.onDropdownVisibleChange(false), [picker]);
  return {
    ...picker, optionList, loading, filter: true, remote: true,
    emptyContent: failed ? t('common.loadFailed') : t('common.empty'),
    innerBottomSlot: failed && optionList.length ? t('common.loadFailed') : undefined,
    onSelect: (id: unknown) => setSelected(optionList.find(option => option.value === id)),
    renderSelectedItem: (item: { value?: unknown; label?: ReactNode }) =>
      selected && selected.value === item.value ? selected.label : item.label
  };
}
