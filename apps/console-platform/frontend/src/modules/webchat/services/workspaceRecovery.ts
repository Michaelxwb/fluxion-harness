import { api, type ApiResponse } from '../../../api/client';

export interface WorkspaceFile {
  path: string;
  kind: 'file' | 'directory';
  size: number;
  modified_ns: number;
}
interface Usage { size_bytes: number; file_count: number }
export interface UsageReport {
  before: Usage;
  current: Usage;
  user: Usage;
  limits: { workspace_bytes: number; user_bytes: number; file_limit: number };
  reason: 'user_size' | 'user_files' | 'workspace_size' | 'workspace_files' | null;
}
export interface Listing { items: WorkspaceFile[]; page: number; page_size: number; total: number }
export interface Plan { plan_id: string; paths: string[]; estimated_bytes: number }
export interface Receipt {
  status: 'cancelled' | 'deleted';
  results: Record<string, 'deleted' | 'absent' | 'changed' | 'unavailable'>;
  usage?: UsageReport;
  usage_pending?: boolean;
}
export function canRetry(report: UsageReport | undefined): boolean {
  return report?.reason === null;
}
export async function workspaceAction<T>(conversation: string, payload: Record<string, unknown>): Promise<T> {
  const { data } = await api.post<ApiResponse<T>>(
    '/webchat/conversations/' + encodeURIComponent(conversation) + '/workspace', payload
  );
  if (data.data === null) throw data;
  return data.data;
}
