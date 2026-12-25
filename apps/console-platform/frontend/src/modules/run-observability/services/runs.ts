import { api, type ApiResponse } from '../../../api/client';
import type { Page } from '../../user-identity/services/users';

export type RunStatus =
  | 'CREATED'
  | 'RUNNING'
  | 'WAITING_TOOL'
  | 'WAITING_INPUT'
  | 'COMPLETED'
  | 'FAILED'
  | 'CANCELLED';

/** API-05 的等待原因：仅 WAITING_TOOL 非空（契约 `muad_contracts.tool_waiting_reason`）。 */
export type WaitReason = 'SUBMISSION' | 'TASK_RESULT' | 'RESUME_READY';

/** 与 `muad_contracts.enums.CompletionMode` 逐字对齐。 */
export type CompletionMode = 'JOIN' | 'DETACH';

/** 与 `muad_contracts.enums.OperationStatus` 逐字对齐（新增枚举值时两侧同步）。 */
export type OperationStatus =
  | 'SUBMIT_PENDING'
  | 'SUBMITTED'
  | 'TASK_ACCEPTED'
  | 'RUNNING'
  | 'RESULT_RECEIVED'
  | 'MATERIALIZED'
  | 'COMPLETED'
  | 'FAILED'
  | 'CANCELLED'
  | 'LATE';

/** 与 `muad_contracts.enums.OperationErrorPhase` 逐字对齐；null 表示无错误。 */
export type OperationErrorPhase = 'SUBMIT' | 'EXECUTE';

/** TaskStatus 复用既有定义（`task.task_execution.status`）。 */
export type TaskStatus = 'QUEUED' | 'RUNNING' | 'WAITING' | 'COMPLETED' | 'FAILED' | 'CANCELLED';

/** API-06：默认 15、上限 100（与后端 `runs.py` 的 Query 约束一致）。 */
export const OPERATIONS_PAGE_SIZE_DEFAULT = 15;
export const OPERATIONS_PAGE_SIZE_MAX = 100;

/** Lightweight outline; event details are loaded separately on expansion. */
export interface RunTimelineEvent {
  seq: number;
  event_type: string;
  stream_type: string | null;
  has_artifact: boolean;
  create_time: string;
  egress?: {
    target: string;
    operation: string;
    method: string | null;
    result_status: string;
    error_code: string | null;
    policy_decision: string;
    audit_id: string;
    business_trace_id?: string | null;
    status_code?: number | null;
    latency_ms?: number | null;
  };
  /** 工具调用被命令审核时的摘要（由审计表关联得出）；未审核时缺省。 */
  adjudication?: {
    decision: string | null;
    adjudicator_ref: string | null;
    final_command_hash: string | null;
    reason?: string | null;
    latency_ms?: number | null;
    mode?: string | null;
    on_unavailable?: string | null;
    source?: string | null;
  };
}

export const EVENT_DETAIL_FIELDS = [
  'tool_name', 'tool_call_id', 'skill_key', 'script', 'status', 'duration_ms',
  'execution_status', 'business_status', 'exit_code',
  'model', 'provider', 'attempt', 'retry_reason', 'input_tokens', 'output_tokens',
  'operation_id', 'task_id', 'task_status', 'completion_mode', 'wait_generation',
  'execution_epoch', 'error_code', 'covers_up_to_seq', 'bytes_before', 'bytes_after', 'operation_status',
  'protocol', 'model_revision',
  'retryable', 'retry_disposition', 'agent_disposition', 'message_source', 'action_owner',
  'gate_reason', 'trigger_tool_call_id', 'source_tool_call_id', 'field', 'fields', 'reason',
  'repair', 'allowed_values', 'entry', 'diagnostic_truncated'
] as const;
export type EventDetailFieldKey = typeof EVENT_DETAIL_FIELDS[number];

export const MODEL_SUMMARY_FIELDS = ['call_count', 'success_count', 'retry_count', 'error_count', 'input_tokens', 'output_tokens', 'duration_ms'] as const;
export interface ModelRunSummary {
  call_count: number;
  success_count: number;
  retry_count: number;
  error_count: number;
  input_tokens: number | null;
  output_tokens: number | null;
  duration_ms: number | null;
}

export interface RunEventDetail {
  seq: number;
  event_type: string;
  text: string | null;
  text_truncated: boolean;
  fields: { key: EventDetailFieldKey; value: string | number }[];
  arguments: { name: string; value: string }[];
  attachments: { id: string | null; filename: string | null; media_type: string | null; size: number | null }[];
  compaction: { layer: string; groups: number | null; bytes_saved: number | null; dropped_records: number | null; retained_from_seq: number | null }[];
  model_state: 'LINKED' | 'UNLINKED' | 'PENDING' | null;
  model_summary: ModelRunSummary | null;
  adjudication: EventAdjudication | null;
}

export interface EventAdjudication {
  decision: string | null;
  source: string | null;
  reason: string | null;
  latency_ms: number | null;
  mode: string | null;
  domain: string | null;
  domain_mode: string | null;
  global_mode: string | null;
  on_unavailable: string | null;
  adjudicator_ref: string | null;
  final_command_hash: string | null;
  command_text?: string | null;
}

export interface RunDetail {
  run_id: string;
  conversation_id: string;
  status: RunStatus;
  agent_id: string;
  agent_name: string | null;
  actor_user_id: string;
  actor_name: string | null;
  trace_id: string;
  start_time: string | null;
  end_time: string | null;
  /** 本 Run 的步骤统计（审计表查询期聚合）；无审计行时全 0，聚合失败为 null（不可用 ≠ 0）。 */
  steps?: { model: number; tool: number; egress: number; retries: number } | null;
  /** WAITING_TOOL/WAITING_INPUT 的等待起点；其余状态为 null。 */
  waiting_since: string | null;
  /** 等待的绝对截止时间（timestamptz）。 */
  deadline_at: string | null;
  waiting_reason: WaitReason | null;
  pending_join_count: number;
  pending_submission_count: number;
  continuation_count: number;
  error_code: string | null;
  error_message: string | null;
  create_time: string;
  update_time: string;
  timeline: RunTimelineEvent[];
  timeline_truncated: boolean;
}

/** API-06 的只读操作轮廓：无 input/result/凭据字段（后端白名单投影）。 */
export interface RunOperationOutline {
  operation_id: string;
  source_tool_call_id: string;
  completion_mode: CompletionMode;
  status: OperationStatus;
  error_phase: OperationErrorPhase | null;
  error_code: string | null;
  /** 受理前为 null——页面不得为它造链接。 */
  task_id: string | null;
  task_status: TaskStatus | null;
  submitted_at: string | null;
  completed_at: string | null;
}

export interface RunOperationListParams {
  page?: number;
  page_size?: number;
}

async function unwrap<T>(response: { data: ApiResponse<T> }): Promise<T> {
  if (response.data.data === null) throw response.data;
  return response.data.data;
}

export async function getRun(id: string): Promise<RunDetail> {
  return unwrap(await api.get<ApiResponse<RunDetail>>(`/runs/${id}`));
}

export async function getRunEventDetail(id: string, seq: number): Promise<RunEventDetail> {
  return unwrap(await api.get<ApiResponse<RunEventDetail>>(`/runs/${id}/events/${seq}`));
}

/**
 * API-06：关联操作分页。响应是封套 `Page`（不是裸数组），默认 15、page_size 上限 100。
 * 服务层夹紧分页参数，组件/hooks 不再各自复述边界。
 */
export async function listRunOperations(
  id: string,
  params: RunOperationListParams = {}
): Promise<Page<RunOperationOutline>> {
  const page = Math.max(1, Math.floor(params.page ?? 1));
  const requested = Math.floor(params.page_size ?? OPERATIONS_PAGE_SIZE_DEFAULT);
  const pageSize = Math.min(Math.max(1, requested), OPERATIONS_PAGE_SIZE_MAX);
  return unwrap(
    await api.get<ApiResponse<Page<RunOperationOutline>>>(`/runs/${id}/operations`, {
      params: { page, page_size: pageSize }
    })
  );
}
