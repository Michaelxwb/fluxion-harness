/**
 * 后台任务列表/详情的单一状态源（design frontend §3.5；TASK-005）。
 *
 * 与定时任务控制器同一纪律：
 *
 * 1. 构造不发请求，也没有定时器/SSE；`load/open/refresh/setPage/loadChildrenPage`
 *    是唯一读取入口。
 * 2. 列表、详情、子任务分页各有 epoch；切换目标/翻页后迟到的旧响应不会覆盖新状态。
 * 3. 刷新失败保留上一份有效内容，只把稳定错误码放进独立字段；404 是显式状态。
 *
 * 子任务翻页复用执行详情路由，只带 `children_page`，本模块不另建 children 请求。
 */

import { CHAT_AUTH_SCOPE, chatContextForScope } from '../../../api/authScope';
import { taskCenterErrorCode } from '../services/taskCenterApi';
import type {
  AgentOption,
  ExecutionDetail,
  TaskCenterClient,
  TaskCenterTaskItem
} from '../types';
import { listFailure, pageQuery, taskAccessDenied, TASK_CENTER_PAGE_SIZE, type AsyncPhase } from './taskCenterState';

export interface BackgroundTaskFilters {
  agentId: string | null;
}

export interface BackgroundTaskListState {
  agents: readonly AgentOption[];
  phase: AsyncPhase;
  items: TaskCenterTaskItem[];
  page: number;
  pageSize: number;
  total: number;
  errorCode: string | null;
  filters: BackgroundTaskFilters;
}

export interface BackgroundTaskDetailState {
  taskId: string | null;
  phase: AsyncPhase;
  detail: ExecutionDetail | null;
  errorCode: string | null;
  childrenPhase: AsyncPhase;
  childrenErrorCode: string | null;
  selectedChildId: string | null;
  childPhase: AsyncPhase;
  childDetail: ExecutionDetail | null;
  childErrorCode: string | null;
}

export type BackgroundTaskListPort = Pick<TaskCenterClient, 'listTasks'>;
export type BackgroundTaskDetailPort = Pick<TaskCenterClient, 'getExecution'>;

export interface BackgroundTaskListController {
  snapshot(): BackgroundTaskListState;
  subscribe(listener: (state: BackgroundTaskListState) => void): () => void;
  load(): Promise<void>;
  refresh(): Promise<void>;
  setFilter(patch: Partial<BackgroundTaskFilters>): Promise<void>;
  setPage(page: number): Promise<void>;
  setPageSize(pageSize: number): Promise<void>;
  invalidate(): void;
  dispose(): void;
}

export interface BackgroundTaskDetailController {
  snapshot(): BackgroundTaskDetailState;
  subscribe(listener: (state: BackgroundTaskDetailState) => void): () => void;
  open(taskId: string): Promise<void>;
  refresh(): Promise<void>;
  loadChildrenPage(page: number): Promise<void>;
  selectChild(childId: string): Promise<void>;
  clearChild(): void;
  retryChild(): Promise<void>;
  invalidate(): void;
  dispose(): void;
}

export function emptyBackgroundTaskListState(): BackgroundTaskListState {
  return {
    agents: [],
    phase: 'IDLE',
    items: [],
    page: 1,
    pageSize: TASK_CENTER_PAGE_SIZE,
    total: 0,
    errorCode: null,
    filters: { agentId: null }
  };
}

export function emptyBackgroundTaskDetailState(): BackgroundTaskDetailState {
  return {
    taskId: null,
    phase: 'IDLE',
    detail: null,
    errorCode: null,
    childrenPhase: 'IDLE',
    childrenErrorCode: null,
    ...emptyChild()
  };
}

function emptyChild() {
  return {
    selectedChildId: null,
    childPhase: 'IDLE' as const,
    childDetail: null,
    childErrorCode: null
  };
}

interface ListRuntime {
  port: BackgroundTaskListPort;
  state: BackgroundTaskListState;
  epoch: number;
  listeners: Set<(state: BackgroundTaskListState) => void>;
}

function setListState(runtime: ListRuntime, patch: Partial<BackgroundTaskListState>): void {
  const state = { ...runtime.state, ...patch };
  runtime.state = state;
  for (const listener of [...runtime.listeners]) listener(state);
}

type ListTarget = Pick<BackgroundTaskListState, 'filters' | 'page' | 'pageSize'>;

async function requestList(runtime: ListRuntime, target?: Partial<ListTarget>): Promise<void> {
  const { state } = runtime;
  const { filters = state.filters, pageSize = state.pageSize } = target ?? {};
  const reset = filters.agentId !== state.filters.agentId || pageSize !== state.pageSize;
  const page = reset ? 1 : target?.page ?? state.page;
  const same = !reset && page === state.page;
  if (target && same && state.phase === 'READY' && state.errorCode === null) return;

  const epoch = ++runtime.epoch;
  const identity = chatContextForScope(CHAT_AUTH_SCOPE);
  const current = () => runtime.epoch === epoch && identity === chatContextForScope(CHAT_AUTH_SCOPE);
  const keep = same && state.items.length > 0;
  setListState(runtime, {
    filters, page, pageSize, phase: keep ? 'READY' : 'LOADING', errorCode: null,
    ...(same ? {} : { items: [], total: 0 })
  });
  try {
    const result = await runtime.port.listTasks({
      ...(filters.agentId === null ? {} : { agent_id: filters.agentId }),
      ...pageQuery(page, pageSize)
    });
    if (current()) setListState(runtime, {
      phase: 'READY', items: result.items, page: result.page, pageSize: result.page_size,
      total: result.total, agents: result.agents ?? [], errorCode: null
    });
  } catch (error) {
    if (!current()) return;
    const code = taskCenterErrorCode(error);
    const denied = taskAccessDenied(code);
    setListState(runtime, { ...listFailure(code, keep && !denied), ...(denied ? { agents: [] } : {}) });
  }
}

export function createBackgroundTaskListController(deps: {
  port: BackgroundTaskListPort;
}): BackgroundTaskListController {
  const runtime: ListRuntime = {
    port: deps.port,
    state: emptyBackgroundTaskListState(),
    epoch: 0,
    listeners: new Set()
  };
  return {
    snapshot: () => runtime.state,
    subscribe(listener) {
      runtime.listeners.add(listener);
      return () => runtime.listeners.delete(listener);
    },
    load: () => requestList(runtime),
    refresh: () => requestList(runtime),
    setFilter: (patch) => requestList(runtime, { filters: { ...runtime.state.filters, ...patch } }),
    setPage: (page) => requestList(runtime, { page: Math.max(1, Math.trunc(page)) }),
    setPageSize: (pageSize) => requestList(runtime, { pageSize: Math.max(1, Math.trunc(pageSize)) }),
    invalidate() {
      runtime.epoch++;
    },
    dispose() {
      runtime.epoch++;
      runtime.listeners.clear();
    }
  };
}

interface DetailRuntime {
  onExecutionChange(): void;
  identity: string | null;
  port: BackgroundTaskDetailPort;
  state: BackgroundTaskDetailState;
  detailEpoch: number;
  childrenEpoch: number;
  childEpoch: number;
  listeners: Set<(state: BackgroundTaskDetailState) => void>;
}

function setDetailState(
  runtime: DetailRuntime,
  patch: Partial<BackgroundTaskDetailState>
): void {
  const previous = runtime.state;
  const state = { ...previous, ...patch };
  if ((previous.detail && previous.detail.execution_id !== state.detail?.execution_id) ||
      previous.selectedChildId !== state.selectedChildId) {
    runtime.onExecutionChange();
  }
  runtime.state = state;
  for (const listener of [...runtime.listeners]) listener(state);
}

function childPageQuery(
  runtime: DetailRuntime,
  page: number
): { children_page: number; children_page_size?: number } {
  const size = runtime.state.detail?.children.page_size ?? 0;
  return size > 0
    ? { children_page: page, children_page_size: size }
    : { children_page: page };
}

function resetDetail(runtime: DetailRuntime, patch: Partial<BackgroundTaskDetailState> = {}): void {
  runtime.detailEpoch++;
  runtime.childrenEpoch++;
  runtime.childEpoch++;
  setDetailState(runtime, { ...emptyBackgroundTaskDetailState(), ...patch });
}

function applyDetail(runtime: DetailRuntime, detail: ExecutionDetail): void {
  const selected = runtime.state.selectedChildId;
  const keep = !selected || detail.children.items.some((item) => item.task_id === selected);
  if (!keep) runtime.childEpoch++;
  setDetailState(runtime, {
    phase: 'READY',
    detail,
    childrenPhase: 'READY',
    childrenErrorCode: null,
    ...(keep ? {} : emptyChild())
  });
}

async function requestDetail(runtime: DetailRuntime, childrenPage: number): Promise<void> {
  const { taskId, selectedChildId, detail } = runtime.state;
  if (taskId === null) return;
  const epoch = ++runtime.detailEpoch;
  const children = ++runtime.childrenEpoch;
  const selection = runtime.childEpoch;
  const current = () => runtime.detailEpoch === epoch && runtime.childrenEpoch === children &&
    runtime.identity === chatContextForScope(CHAT_AUTH_SCOPE);
  setDetailState(runtime, {
    phase: detail ? 'READY' : 'LOADING',
    errorCode: null,
    childrenPhase: detail ? 'READY' : 'IDLE'
  });
  try {
    const result = await runtime.port.getExecution(taskId, childPageQuery(runtime, childrenPage));
    if (!current()) return;
    applyDetail(runtime, result);
  } catch (error) {
    if (!current()) return;
    const errorCode = taskCenterErrorCode(error);
    if (taskAccessDenied(errorCode)) {
      resetDetail(runtime, { taskId, phase: 'ERROR', errorCode });
      return;
    }
    setDetailState(runtime, { phase: detail ? 'READY' : 'ERROR', errorCode });
  }
  if (selectedChildId && current() && runtime.childEpoch === selection) {
    await requestChildExecution(runtime, selectedChildId);
  }
}

async function requestChildrenPage(runtime: DetailRuntime, page: number): Promise<void> {
  const { taskId, detail } = runtime.state;
  if (taskId === null || detail === null) return;
  const epoch = ++runtime.childrenEpoch;
  const current = () => runtime.childrenEpoch === epoch &&
    runtime.identity === chatContextForScope(CHAT_AUTH_SCOPE);
  setDetailState(runtime, { childrenPhase: 'LOADING', childrenErrorCode: null });
  try {
    const result = await runtime.port.getExecution(taskId, childPageQuery(runtime, page));
    if (current()) applyDetail(runtime, result);
  } catch (error) {
    if (!current()) return;
    const errorCode = taskCenterErrorCode(error);
    if (taskAccessDenied(errorCode)) {
      resetDetail(runtime, { taskId, phase: 'ERROR', errorCode });
      return;
    }
    setDetailState(runtime, { childrenPhase: 'ERROR', childrenErrorCode: errorCode });
  }
}

async function requestChildExecution(runtime: DetailRuntime, childId: string): Promise<void> {
  const epoch = ++runtime.childEpoch;
  const current = () => runtime.childEpoch === epoch &&
    runtime.identity === chatContextForScope(CHAT_AUTH_SCOPE);
  setDetailState(runtime, {
    selectedChildId: childId,
    childPhase: 'LOADING',
    childDetail: null,
    childErrorCode: null
  });
  try {
    const detail = await runtime.port.getExecution(childId);
    if (!current()) return;
    setDetailState(runtime, {
      childPhase: 'READY',
      childDetail: detail,
      childErrorCode: null
    });
  } catch (error) {
    if (!current()) return;
    const childErrorCode = taskCenterErrorCode(error);
    if (taskAccessDenied(childErrorCode)) runtime.onExecutionChange();
    setDetailState(runtime, { childPhase: 'ERROR', childErrorCode });
  }
}

export function createBackgroundTaskDetailController(
  deps: Pick<DetailRuntime, 'port' | 'onExecutionChange'>
): BackgroundTaskDetailController {
  const runtime: DetailRuntime = {
    ...deps,
    identity: chatContextForScope(CHAT_AUTH_SCOPE),
    state: emptyBackgroundTaskDetailState(),
    detailEpoch: 0,
    childrenEpoch: 0,
    childEpoch: 0,
    listeners: new Set()
  };
  const invalidate = () => resetDetail(runtime);
  return {
    snapshot: () => runtime.state,
    subscribe(listener) {
      runtime.listeners.add(listener);
      return () => runtime.listeners.delete(listener);
    },
    async open(taskId) {
      const id = taskId.trim();
      if (!id || (runtime.state.taskId === id && runtime.state.detail)) return;
      if (runtime.state.taskId !== id) resetDetail(runtime, { taskId: id });
      await requestDetail(runtime, 1);
    },
    refresh: () => requestDetail(runtime, runtime.state.detail?.children.page ?? 1),
    loadChildrenPage: (page) => requestChildrenPage(runtime, Math.max(1, Math.trunc(page))),
    async selectChild(childId) {
      const id = childId.trim();
      if (!id || (runtime.state.selectedChildId === id && runtime.state.childDetail)) return;
      await requestChildExecution(runtime, id);
    },
    clearChild() {
      runtime.childEpoch++;
      setDetailState(runtime, emptyChild());
    },
    async retryChild() {
      const childId = runtime.state.selectedChildId;
      if (childId !== null) await requestChildExecution(runtime, childId);
    },
    invalidate,
    dispose() {
      runtime.listeners.clear();
      invalidate();
    }
  };
}
