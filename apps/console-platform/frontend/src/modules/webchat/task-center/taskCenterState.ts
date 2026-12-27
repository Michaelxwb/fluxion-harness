/**
 * 任务中心列表/详情的单一状态源（design frontend §3.3、§3.5、§3.6；TASK-027）。
 *
 * 三条硬约束：
 *
 * 1. **只在用户可见、用户触发时读取**：控制器自身不带定时器、不订阅 SSE；构造不发请求，
 *    `load/open/refresh/setPage/loadFires/openExecution` 是唯一的读取入口。Tab 隐藏时页面
 *    不挂载（TASK-026 的 Tab 壳保证），因此切走就没有后台轮询。
 * 2. **过期响应按 epoch 丢弃**：列表、详情、Fire 分页、Execution 各有自己的 epoch；筛选/翻页
 *    或切换 Schedule 之后迟到的旧响应不会覆盖新状态。
 * 3. **失败不清空有效内容**：刷新失败保留上一份列表/详情/Fire，只把错误码放在独立字段；
 *    徽标失败不阻塞列表。404 是显式状态，不静默回列表。
 *
 * 状态只存服务端事实的投影；不把同一份事实复制到多个组件（列表/详情各自一个控制器）。
 */

import { CHAT_AUTH_SCOPE, chatContextForScope } from '../../../api/authScope';
import { taskCenterErrorCode } from '../services/taskCenterApi';
import { isWebchatAuthError } from '../services/webchatApi';
import type {
  DstEvent,
  FireItem,
  HistoryRetention,
  ScheduleDetail,
  ExecutionDetail,
  ScheduleListItem,
  ScheduleListPage,
  ScheduleMode,
  ScheduleStatus,
  TaskCenterBadges,
  TaskCenterClient,
  WebchatPageQuery
} from '../types';

export type AsyncPhase = 'IDLE' | 'LOADING' | 'READY' | 'ERROR';

/** 与 Console 列表统一：默认每页 15 条，PaginationFooter 的选项也从 15 起。 */
export const TASK_CENTER_PAGE_SIZE = 15;
/** 运行列表固定每页 10 条：一屏能扫更多运行，分页只在超出时出现。 */
export const SCHEDULE_FIRE_PAGE_SIZE = 10;

/** 授权范围里的 Agent 过滤；`null` = 全部授权 Agent（服务端按授权集合取交集）。 */
export interface ScheduleFilters {
  agentId: string | null;
  status: ScheduleStatus | null;
  mode: ScheduleMode | null;
}

export interface ScheduleListState {
  phase: AsyncPhase;
  items: ScheduleListItem[];
  page: number;
  pageSize: number;
  total: number;
  errorCode: string | null;
  badges: TaskCenterBadges | null;
  badgesErrorCode: string | null;
  filters: ScheduleFilters;
}

export interface FireHistoryState {
  phase: AsyncPhase;
  items: FireItem[];
  dstEvents: DstEvent[];
  retention: HistoryRetention | null;
  page: number;
  pageSize: number;
  total: number;
  errorCode: string | null;
}

export type ExecutionPhase = 'IDLE' | 'LOADING' | 'READY' | 'ERROR';

export interface ExecutionState {
  phase: ExecutionPhase;
  executionId: string | null;
  detail: ExecutionDetail | null;
  errorCode: string | null;
}

export interface ScheduleDetailState {
  scheduleId: string | null;
  agentId: string | null;
  phase: AsyncPhase;
  detail: ScheduleDetail | null;
  errorCode: string | null;
  fires: FireHistoryState;
  execution: ExecutionState;
}

/** 页面只消费这两个端口的这些方法（任务中心 typed client 是唯一实现）。 */
export type ScheduleListPort = Pick<TaskCenterClient, 'listSchedules' | 'getBadges'>;
export type ScheduleDetailPort = Pick<
  TaskCenterClient,
  'getSchedule' | 'listFires' | 'getExecution'
>;

export interface ScheduleListController {
  snapshot(): ScheduleListState;
  subscribe(listener: (state: ScheduleListState) => void): () => void;
  /** 当前筛选与页码的显式读取（首屏由 Tab 挂载触发，后续都由用户动作触发）。 */
  load(): Promise<void>;
  /** 保留当前内容的刷新（失败不清空）。 */
  refresh(): Promise<void>;
  setFilter(patch: Partial<ScheduleFilters>): Promise<void>;
  setPage(page: number): Promise<void>;
  setPageSize(pageSize: number): Promise<void>;
  dispose(): void;
}

export interface ScheduleDetailController {
  snapshot(): ScheduleDetailState;
  subscribe(listener: (state: ScheduleDetailState) => void): () => void;
  open(scheduleId: string, agentId?: string | null): Promise<void>;
  refresh(): Promise<void>;
  loadFires(page: number): Promise<void>;
  openExecution(executionId: string): Promise<void>;
  closeExecution(): void;
  invalidate(): void;
  dispose(): void;
}

/** 空态：没有数据、没有读取，更不伪造计数。 */
export function emptyScheduleListState(): ScheduleListState {
  return {
    phase: 'IDLE',
    items: [],
    page: 1,
    pageSize: TASK_CENTER_PAGE_SIZE,
    total: 0,
    errorCode: null,
    badges: null,
    badgesErrorCode: null,
    filters: { agentId: null, status: null, mode: null }
  };
}

function emptyFireHistory(): FireHistoryState {
  return {
    phase: 'IDLE',
    items: [],
    dstEvents: [],
    retention: null,
    page: 1,
    pageSize: SCHEDULE_FIRE_PAGE_SIZE,
    total: 0,
    errorCode: null
  };
}

function emptyExecution(): ExecutionState {
  return { phase: 'IDLE', executionId: null, detail: null, errorCode: null };
}

export function emptyScheduleDetailState(): ScheduleDetailState {
  return {
    scheduleId: null,
    agentId: null,
    phase: 'IDLE',
    detail: null,
    errorCode: null,
    fires: emptyFireHistory(),
    execution: emptyExecution()
  };
}

/** 分页参数只发送调用方已知的值：运行列表首屏固定 10 条，翻页沿用服务端返回的 page_size。 */
function pageQuery(page: number, pageSize: number): WebchatPageQuery {
  const query: WebchatPageQuery = { page };
  if (pageSize > 0) query.page_size = pageSize;
  return query;
}

function agentQuery(agentId: string | null): { agent_id?: string } {
  return agentId === null ? {} : { agent_id: agentId };
}

/** 该错误码是否表示「不存在或无权访问」——页面显示 404 态，不静默回列表。 */
const NOT_FOUND_CODES: ReadonlySet<string> = new Set<string>([
  'SCHEDULE_NOT_FOUND',
  'COMMON_NOT_FOUND',
  'TASK_ARTIFACT_NOT_FOUND'
]);

export function isNotFoundCode(code: string | null): boolean {
  return code !== null && NOT_FOUND_CODES.has(code);
}

interface ListRuntime {
  port: ScheduleListPort;
  state: ScheduleListState;
  epoch: number;
  listeners: Set<(state: ScheduleListState) => void>;
}

function publishList(runtime: ListRuntime): void {
  const snapshot = runtime.state;
  for (const listener of [...runtime.listeners]) listener(snapshot);
}

function setListState(runtime: ListRuntime, patch: Partial<ScheduleListState>): void {
  runtime.state = { ...runtime.state, ...patch };
  publishList(runtime);
}

function applyListPage(runtime: ListRuntime, page: ScheduleListPage): void {
  setListState(runtime, {
    phase: 'READY',
    items: page.items,
    page: page.page,
    pageSize: page.page_size,
    total: page.total,
    errorCode: null
  });
}

async function requestList(runtime: ListRuntime): Promise<void> {
  const epoch = ++runtime.epoch;
  const { filters, page, pageSize } = runtime.state;
  // 有旧内容时保持 READY（轻量 loading），首屏才显示骨架。
  setListState(runtime, { phase: runtime.state.items.length > 0 ? 'READY' : 'LOADING' });

  const listTask = runtime.port
    .listSchedules({
      ...agentQuery(filters.agentId),
      ...(filters.status === null ? {} : { status: filters.status }),
      ...(filters.mode === null ? {} : { mode: filters.mode }),
      ...pageQuery(page, pageSize)
    })
    .then(
      (result) => {
        if (runtime.epoch !== epoch) return;
        applyListPage(runtime, result);
      },
      (error: unknown) => {
        if (runtime.epoch !== epoch) return;
        // 刷新失败保留有效旧内容；只有一条都没有时才是错误态。
        setListState(runtime, {
          phase: runtime.state.items.length > 0 ? 'READY' : 'ERROR',
          errorCode: taskCenterErrorCode(error)
        });
      }
    );

  // 徽标与列表同一 Agent 范围；徽标失败不阻塞列表，也不清空旧徽标。
  const badgeTask = runtime.port.getBadges(agentQuery(filters.agentId)).then(
    (badges) => {
      if (runtime.epoch !== epoch) return;
      setListState(runtime, { badges, badgesErrorCode: null });
    },
    (error: unknown) => {
      if (runtime.epoch !== epoch) return;
      setListState(runtime, { badgesErrorCode: taskCenterErrorCode(error) });
    }
  );

  await Promise.all([listTask, badgeTask]);
}

/** 列表控制器：单一筛选/分页状态，徽标与列表共享同一 Agent 范围。 */
export function createScheduleListController(deps: { port: ScheduleListPort }): ScheduleListController {
  const runtime: ListRuntime = {
    port: deps.port,
    state: emptyScheduleListState(),
    epoch: 0,
    listeners: new Set()
  };
  return {
    snapshot: () => runtime.state,
    subscribe(listener) {
      runtime.listeners.add(listener);
      return () => {
        runtime.listeners.delete(listener);
      };
    },
    load: () => requestList(runtime),
    refresh: () => requestList(runtime),
    async setFilter(patch) {
      runtime.state = {
        ...runtime.state,
        filters: { ...runtime.state.filters, ...patch },
        page: 1
      };
      publishList(runtime);
      await requestList(runtime);
    },
    async setPage(page) {
      const target = Math.max(1, Math.trunc(page));
      if (target === runtime.state.page && runtime.state.phase === 'READY') return;
      runtime.state = { ...runtime.state, page: target };
      publishList(runtime);
      await requestList(runtime);
    },
    async setPageSize(pageSize) {
      const target = Math.max(1, Math.trunc(pageSize));
      if (target === runtime.state.pageSize && runtime.state.phase === 'READY') return;
      runtime.state = { ...runtime.state, pageSize: target, page: 1 };
      publishList(runtime);
      await requestList(runtime);
    },
    dispose() {
      runtime.epoch += 1;
      runtime.listeners.clear();
    }
  };
}

export function createScheduleDetailController(deps: {
  port: ScheduleDetailPort;
  onExecutionChange?(): void;
}): ScheduleDetailController {
  return new ScheduleDetails(deps.port, deps.onExecutionChange);
}

function pageExecution(items: FireItem[], previous: string | null): string | null {
  if (previous && items.some((item) => item.execution_id === previous)) return previous;
  return items.find((item) => item.execution_id)?.execution_id ?? null;
}

class ScheduleDetails implements ScheduleDetailController {
  private state = emptyScheduleDetailState();
  private readonly listeners = new Set<(state: ScheduleDetailState) => void>();
  private context = chatContextForScope(CHAT_AUTH_SCOPE);
  private detailEpoch = 0;
  private firesEpoch = 0;
  private executionEpoch = 0;

  constructor(
    private readonly port: ScheduleDetailPort,
    private readonly onExecutionChange?: () => void
  ) {}

  snapshot = () => this.state;

  subscribe = (listener: (state: ScheduleDetailState) => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  private publish(patch: Partial<ScheduleDetailState>): void {
    if (patch.execution && patch.execution.executionId !== this.state.execution.executionId) {
      this.onExecutionChange?.();
    }
    this.state = { ...this.state, ...patch };
    for (const listener of this.listeners) listener(this.state);
  }

  private currentIdentity(): boolean {
    return this.context === chatContextForScope(CHAT_AUTH_SCOPE);
  }

  private reset(patch: Partial<ScheduleDetailState>): void {
    this.detailEpoch++;
    this.firesEpoch++;
    this.executionEpoch++;
    this.publish({ ...emptyScheduleDetailState(), ...patch });
  }

  private denied(error: unknown, errorCode: string): boolean {
    if (!isNotFoundCode(errorCode) && errorCode !== 'FORBIDDEN' && !isWebchatAuthError(error)) {
      return false;
    }
    const { scheduleId, agentId } = this.state;
    this.reset({ scheduleId, agentId, phase: 'ERROR', errorCode });
    return true;
  }

  async open(scheduleId: string, agentId: string | null = null): Promise<void> {
    const id = scheduleId.trim();
    if (!id) return;
    const agent = agentId?.trim() || null;
    if (this.currentIdentity() && this.state.scheduleId === id && this.state.agentId === agent) {
      if (this.state.detail !== null) return;
    } else {
      this.context = chatContextForScope(CHAT_AUTH_SCOPE);
      this.reset({ scheduleId: id, agentId: agent });
    }
    await this.refresh();
  }

  async refresh(): Promise<void> {
    const { scheduleId, agentId, detail, execution } = this.state;
    if (!scheduleId || !this.currentIdentity()) return;
    const epoch = ++this.detailEpoch;
    const history = ++this.firesEpoch;
    const selection = this.executionEpoch;
    const current = () => this.detailEpoch === epoch && this.currentIdentity();
    const unchanged = () =>
      current() && this.firesEpoch === history && this.executionEpoch === selection;
    this.publish({ phase: detail ? 'READY' : 'LOADING', errorCode: null });
    let items: FireItem[] = [];
    try {
      const updated = await this.port.getSchedule(scheduleId, agentQuery(agentId));
      if (!current()) return;
      this.publish({ phase: 'READY', detail: updated, errorCode: null });
      if (!unchanged()) return;
      items = await this.readFires(scheduleId, 1, history);
    } catch (error) {
      const errorCode = taskCenterErrorCode(error);
      if (!current() || this.denied(error, errorCode)) return;
      this.publish({ phase: detail ? 'READY' : 'ERROR', errorCode });
    }
    // 只从本轮成功返回的页选择。暂时失败或本页无可选执行，仍可独立刷新原执行。
    if (!unchanged()) return;
    const selected = pageExecution(items, execution.executionId) ?? execution.executionId;
    if (selected) await this.openExecution(selected);
  }

  async loadFires(page: number): Promise<void> {
    const { scheduleId, execution } = this.state;
    if (!scheduleId || !this.currentIdentity()) return;
    const history = ++this.firesEpoch;
    const selection = this.executionEpoch;
    const items = await this.readFires(scheduleId, Math.max(1, Math.trunc(page)), history);
    if (!items.length || history !== this.firesEpoch || selection !== this.executionEpoch ||
        !this.currentIdentity()) return;
    const selected = pageExecution(items, execution.executionId);
    if (selected === execution.executionId) return;
    if (selected) await this.openExecution(selected);
    else this.closeExecution();
  }

  private async readFires(scheduleId: string, page: number, epoch: number): Promise<FireItem[]> {
    const { fires } = this.state;
    const current = () => this.firesEpoch === epoch && this.currentIdentity();
    this.publish({ fires: { ...fires, phase: fires.items.length ? 'READY' : 'LOADING', page } });
    try {
      const result = await this.port.listFires(scheduleId, pageQuery(page, fires.pageSize));
      if (!current()) return [];
      this.publish({
        fires: {
          phase: 'READY',
          items: result.items,
          dstEvents: result.dst_events,
          retention: result.retention,
          page: result.page,
          pageSize: result.page_size,
          total: result.total,
          errorCode: null
        }
      });
      return result.items;
    } catch (error) {
      const errorCode = taskCenterErrorCode(error);
      if (current() && !this.denied(error, errorCode)) {
        this.publish({ fires: { ...fires, phase: fires.items.length ? 'READY' : 'ERROR', errorCode } });
      }
      return [];
    }
  }

  async openExecution(executionId: string): Promise<void> {
    const id = executionId.trim();
    if (!id || !this.currentIdentity()) return;
    const epoch = ++this.executionEpoch;
    const current = () => this.executionEpoch === epoch && this.currentIdentity();
    const execution = { ...emptyExecution(), executionId: id };
    this.publish({ execution: { ...execution, phase: 'LOADING' } });
    try {
      const detail = await this.port.getExecution(id);
      if (current()) this.publish({ execution: { ...execution, phase: 'READY', detail } });
    } catch (error) {
      if (!current()) return;
      this.publish({ execution: { ...execution, phase: 'ERROR', errorCode: taskCenterErrorCode(error) } });
    }
  }

  closeExecution(): void {
    this.executionEpoch++;
    this.publish({ execution: emptyExecution() });
  }

  invalidate(): void {
    this.reset({});
  }

  dispose(): void {
    this.listeners.clear();
    this.invalidate();
  }
}
