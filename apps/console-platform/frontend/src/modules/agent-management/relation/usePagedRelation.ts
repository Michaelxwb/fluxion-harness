import { useCallback, useEffect, useRef, useState } from 'react';

import type { Page } from '../../user-identity/services/users';

export interface PagedRelation<T> {
  items: T[];
  total: number;
  page: number;
  pageSize: number;
  loading: boolean;
  failed: boolean;
  reload(): Promise<void>;
  setPage(page: number): void;
  setPageSize(pageSize: number): void;
}

/**
 * 关系 Tab 的页级状态机：首次激活才取数、切 Tab 保留页码、请求序号丢弃过期响应、
 * 当前页被删空时回落到最后一个合法页重取。`loadPage` 需稳定（useCallback）。
 */
export function usePagedRelation<T>(
  loadPage: (page: number, pageSize: number) => Promise<Page<T>>,
  options: { pageSize?: number; enabled?: boolean } = {}
): PagedRelation<T> {
  const enabled = options.enabled ?? true;
  const [items, setItems] = useState<T[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPageState] = useState(1);
  const [pageSize, setPageSizeState] = useState(options.pageSize ?? 15);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const requestSeq = useRef(0);
  const loadPageRef = useRef(loadPage);
  loadPageRef.current = loadPage;

  const fetchPage = useCallback(async (targetPage: number, targetSize: number) => {
    const current = ++requestSeq.current;
    setLoading(true);
    setFailed(false);
    try {
      let value = await loadPageRef.current(targetPage, targetSize);
      if (current !== requestSeq.current) {
        return;
      }
      const lastPage = Math.max(1, Math.ceil(value.total / targetSize));
      if (targetPage > lastPage) {
        // 状态变化后当前页超界：回落到最后一个合法页重取，不展示空页。
        value = await loadPageRef.current(lastPage, targetSize);
        if (current !== requestSeq.current) {
          return;
        }
        setPageState(lastPage);
      }
      setItems(value.items);
      setTotal(value.total);
    } catch {
      if (current === requestSeq.current) {
        setFailed(true);
      }
    } finally {
      if (current === requestSeq.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(
    () => () => {
      requestSeq.current += 1;
    },
    []
  );

  // 首次激活 Tab 才取数；之后切 Tab 返回不重复请求，页码自然保留。
  useEffect(() => {
    if (enabled && !loaded) {
      setLoaded(true);
      void fetchPage(page, pageSize);
    }
  }, [enabled, loaded, page, pageSize, fetchPage]);

  const reload = useCallback((): Promise<void> => {
    if (!loaded) {
      return Promise.resolve();
    }
    return fetchPage(page, pageSize);
  }, [loaded, page, pageSize, fetchPage]);

  const setPage = useCallback(
    (next: number) => {
      const target = Math.max(1, Math.floor(next));
      setPageState(target);
      if (loaded) {
        void fetchPage(target, pageSize);
      }
    },
    [loaded, pageSize, fetchPage]
  );

  const setPageSize = useCallback(
    (next: number) => {
      const size = Math.max(1, Math.floor(next));
      setPageSizeState(size);
      setPageState(1);
      if (loaded) {
        void fetchPage(1, size);
      }
    },
    [loaded, fetchPage]
  );

  return { items, total, page, pageSize, loading, failed, reload, setPage, setPageSize };
}
