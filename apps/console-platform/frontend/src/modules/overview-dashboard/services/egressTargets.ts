import { api, type ApiResponse } from '../../../api/client';

interface RawTarget {
  url: string;
  method: string | null;
  platform_name: string | null;
  request_count: number;
  blocked_count: number;
}

interface RawEgressTargets {
  generated_at: string;
  timezone: string;
  request_count: number;
  sent_count: number;
  completed_count: number;
  failed_count: number;
  blocked_count: number;
  average_latency_ms: number | null;
  total: number;
  items: RawTarget[];
}

export interface EgressQuery {
  days: number;
  page: number;
  pageSize: number;
}

export async function getEgressTargets({ days, page, pageSize }: EgressQuery, signal: AbortSignal) {
  const response = await api.get<ApiResponse<RawEgressTargets>>('/egress/targets', {
    params: { days, page, page_size: pageSize },
    signal
  });
  const data = response.data.data;
  if (data === null) throw response.data;
  return {
    timezone: data.timezone,
    generatedAt: data.generated_at,
    requestCount: data.request_count,
    sentCount: data.sent_count,
    completedCount: data.completed_count,
    failedCount: data.failed_count,
    blockedCount: data.blocked_count,
    averageLatencyMs: data.average_latency_ms,
    total: data.total,
    items: data.items.map((row, index) => ({
      key: `${page}-${index}`,
      url: row.url,
      method: row.method,
      platformName: row.platform_name,
      requestCount: row.request_count,
      blockedCount: row.blocked_count
    }))
  };
}

export type EgressTargets = Awaited<ReturnType<typeof getEgressTargets>>;
