import { useEffect, useState } from 'react';

import { getEgressTargets, type EgressQuery, type EgressTargets } from '../services/egressTargets';

const INITIAL_QUERY = { days: 7, page: 1, pageSize: 10 };

export function useEgressTargets() {
  const [query, setQuery] = useState<EgressQuery>(INITIAL_QUERY);
  const [result, setResult] = useState<{ query: EgressQuery; data: EgressTargets } | null>(null);
  const [completed, setCompleted] = useState<{ query: EgressQuery; failed: boolean } | null>(null);
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    getEgressTargets(query, controller.signal).then(
      (data) => {
        if (controller.signal.aborted) return;
        const lastPage = Math.max(1, Math.ceil(data.total / query.pageSize));
        if (query.page > lastPage) {
          setQuery((current) => current === query ? { ...query, page: lastPage } : current);
          return;
        }
        setResult({ query, data });
        setCompleted({ query, failed: false });
      },
      () => {
        if (!controller.signal.aborted) setCompleted({ query, failed: true });
      }
    );
    return () => controller.abort();
  }, [query, refresh]);

  const change = (patch: Partial<EgressQuery>) => setQuery((previous) => ({ ...previous, ...patch }));
  return {
    query,
    data: result?.query.days === query.days ? result.data : null,
    items: result?.query === query ? result.data.items : [],
    loading: completed?.query !== query,
    failed: completed?.query === query && completed.failed,
    change,
    reload: () => { setCompleted(null); setRefresh((count) => count + 1); }
  };
}
