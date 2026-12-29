import { useCallback, useEffect, useState } from 'react';
import { readSummary } from './services/usage';
import { change, defaultScope, initial, type Query, type UsageScope } from './state';

export interface UsageLoad<T> {
  data?: T;
  failed?: boolean;
  loading: boolean;
  retry(): void;
}

export function useUsageData<T>(load: (signal: AbortSignal) => Promise<T>, enabled = true): UsageLoad<T> {
  const [state, setState] = useState<Omit<UsageLoad<T>, 'retry'>>({ loading: true });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    setState(current => ({ data: current.data, loading: true }));
    load(controller.signal).then(data => {
      if (!controller.signal.aborted) setState({ data, loading: false });
    }).catch(() => {
      if (!controller.signal.aborted) {
        setState(current => ({ data: current.data, failed: true, loading: false }));
      }
    });
    return () => controller.abort();
  }, [load, attempt, enabled]);
  return { ...state, retry: () => setAttempt(count => count + 1) };
}

export function useUsageDashboard(active: boolean) {
  const [scope, setScope] = useState<UsageScope>(defaultScope);
  const [query, setQuery] = useState(initial);
  const summary = useUsageData(useCallback(signal => readSummary(scope, signal), [scope]), active);
  const update = (patch: Partial<Query>) => setQuery(current => change(current, patch));
  const apply = (next: UsageScope) => {
    setScope(next);
    setQuery(current => change(current, { dimension: current.dimension, slot: undefined }));
  };
  return { scope, query, summary, update, apply };
}
