import { api, type ApiResponse } from '../../../api/client';
import type { Query, Usage, UsageScope } from '../state';

export interface Cell extends Usage {
  slot: string;
  requests: number;
  ranges: [string, string][];
}
export interface Summary {
  start: string;
  end: string;
  timezone: string;
  sparse_days: boolean;
  bands: (Usage & { lower: number; requests: number })[];
  cells: Cell[];
  trend: (Usage & { slot: string; requests: number })[];
}
interface Run extends Usage {
  run_id: string;
  trace_id: string;
  channel_type: string | null;
  task_family: string | null;
  user_name: string;
  agent_name: string;
  status: string;
  create_time: string;
  band: number | null;
}
interface Group extends Usage {
  group_id: string;
  name: string;
  requests: number;
}
export interface Page<T> {
  items: T[];
  page: number;
  page_size: number;
  total: number;
}

export async function readUsage<T>(path: string, params: object, signal: AbortSignal): Promise<T> {
  const response = await api.get<ApiResponse<T>>(path, { params, signal });
  if (!response.data.data) throw new Error('Missing usage response');
  return response.data.data;
}

export function readSummary(scope: UsageScope, signal: AbortSignal) {
  return readUsage<Summary>('/usage/summary', scope, signal);
}

export async function readResults(query: Query, scope: UsageScope, signal: AbortSignal) {
  const { groupPage, groupName, page, pageSize, ...drilldown } = query;
  const page_size = Math.min(pageSize, 100);
  const apiPage = (page - 1) * (pageSize / page_size) + 1;
  const params = { ...scope, ...drilldown, page_size };
  const first = await readUsage<Page<Run | Group>>('/usage/results', { ...params, page: apiPage }, signal);
  const items = [...first.items];
  // The list contract caps each API page at 100 rows.
  if (pageSize > page_size && apiPage * page_size < first.total) {
    const second = await readUsage<Page<Run | Group>>('/usage/results', { ...params, page: apiPage + 1 }, signal);
    items.push(...second.items);
  }
  return { ...first, items, page, page_size: pageSize, dimension: query.dimension };
}
