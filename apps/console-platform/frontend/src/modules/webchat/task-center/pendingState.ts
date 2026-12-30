/**
 * 待处理视图的状态（TASK-028）：HUMAN 与 NEEDS_ATTENTION 同一次服务端分页，
 * 回答 Human 提问后刷新 pending + badges，失败时保留当前内容并给出可重试的错误。
 *
 * 幂等键在一次提交内保持不变：重试同一次回答必须复用同一个 key，否则服务端会把
 * 它当成第二次回答（`human-respond` 台账按 key + 指纹判定重放）。
 */
import { taskCenterErrorCode } from '../services/taskCenterApi';
import { deniedScope } from './taskCenterState';
import type {
  PendingItem,
  PendingPage,
  TaskCenterBadges,
  TaskCenterClient
} from '../types';

export type PendingPhase = 'IDLE' | 'LOADING' | 'READY' | 'ERROR';
export type PendingKind = 'HUMAN' | 'NEEDS_ATTENTION' | null;
export type Submission =
  | { phase: 'SUBMITTING' | 'ANSWERED' }
  | { phase: 'ERROR'; errorCode: string };

export interface PendingState {
  phase: PendingPhase;
  items: PendingItem[];
  page: number;
  pageSize: number;
  total: number;
  kind: PendingKind;
  agentId: string | null;
  errorCode: string | null;
  badges: TaskCenterBadges | null;
  badgesErrorCode: string | null;
  submissions: ReadonlyMap<string, Submission>;
}

export type PendingPort = Pick<TaskCenterClient, 'listPending' | 'getBadges' | 'respondHuman'>;

export interface PendingController {
  snapshot(): PendingState;
  subscribe(listener: (state: PendingState) => void): () => void;
  load(): Promise<void>;
  refresh(): Promise<void>;
  setKind(kind: PendingKind): Promise<void>;
  setPage(page: number): Promise<void>;
  setAgentId(agentId: string | null): Promise<void>;
  /** 回答一个 Human 提问；成功刷新 pending+badges，失败保留内容。 */
  respond(
    interactionId: string,
    response: Record<string, unknown>,
    idempotencyKey: string
  ): Promise<void>;
  invalidate(): void;
  dispose(): void;
}

export function emptyPendingState(): PendingState {
  return {
    phase: 'IDLE',
    items: [],
    page: 1,
    pageSize: 20,
    total: 0,
    kind: null,
    agentId: null,
    errorCode: null,
    badges: null,
    badgesErrorCode: null,
    submissions: new Map()
  };
}

export function createPendingController(deps: { port: PendingPort }): PendingController {
  return new PendingRequests(deps.port);
}

class PendingRequests implements PendingController {
  private state = emptyPendingState();
  private readonly listeners = new Set<(state: PendingState) => void>();
  private epoch = 0;
  private readonly attempts = new Map<string, { body: string; key: string }>();
  private pendingRefresh: Promise<void> | null = null;

  constructor(private readonly port: PendingPort) {}

  snapshot = () => this.state;

  subscribe = (listener: (state: PendingState) => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  private publish(patch: Partial<PendingState>): void {
    this.state = { ...this.state, ...patch };
    for (const listener of this.listeners) listener(this.state);
  }

  private setSubmission(id: string, status: Submission): void {
    this.publish({ submissions: new Map(this.state.submissions).set(id, status) });
  }

  private changeView(patch: Partial<PendingState>): void {
    this.attempts.clear();
    this.publish({ ...patch, submissions: new Map() });
  }

  private pageSubmissions(items: PendingItem[]): ReadonlyMap<string, Submission> {
    if (!this.state.submissions.size) return this.state.submissions;
    const ids = new Set(items.flatMap(item => item.kind === 'HUMAN' ? [item.interaction_id] : []));
    const submissions = new Map(this.state.submissions);
    for (const [id, status] of submissions) {
      if (status.phase === 'SUBMITTING' || ids.has(id)) continue;
      this.attempts.delete(id);
      submissions.delete(id);
    }
    return submissions;
  }

  private revoke(errorCode: string, badge: boolean): boolean {
    const denied = deniedScope(errorCode, badge, this.state.agentId);
    if (!denied) return false;
    // 同一范围的另一份响应和未完成的回答都不能恢复撤权前的内容。
    this.epoch++;
    this.pendingRefresh = null;
    this.changeView(denied);
    return true;
  }

  private failRead(current: number, error: unknown, badge: boolean): void {
    if (current !== this.epoch) return;
    const errorCode = errorCodeOf(error);
    if (this.revoke(errorCode, badge)) return;
    this.publish(badge ? { badgesErrorCode: errorCode } : { phase: 'ERROR', errorCode });
  }

  private async readList(current: number): Promise<void> {
    try {
      const page: PendingPage = await this.port.listPending({
        agent_id: this.state.agentId ?? undefined,
        kind: this.state.kind ?? undefined,
        page: this.state.page,
        page_size: this.state.pageSize
      });
      if (current !== this.epoch) return;
      this.publish({
        phase: 'READY',
        items: page.items,
        submissions: this.pageSubmissions(page.items),
        page: page.page,
        pageSize: page.page_size,
        total: page.total,
        errorCode: null
      });
    } catch (error) {
      this.failRead(current, error, false);
    }
  }

  private async readBadges(current: number): Promise<void> {
    try {
      const badges = await this.port.getBadges({ agent_id: this.state.agentId ?? undefined });
      if (current === this.epoch) this.publish({ badges, badgesErrorCode: null });
    } catch (error) {
      this.failRead(current, error, true);
    }
  }

  private async read(keepContent: boolean, withBadges: boolean): Promise<void> {
    this.pendingRefresh = null;
    const current = ++this.epoch;
    this.publish({
      phase: keepContent && this.state.items.length > 0 ? this.state.phase : 'LOADING',
      errorCode: keepContent ? this.state.errorCode : null
    });
    await Promise.all([this.readList(current), withBadges && this.readBadges(current)]);
  }

  load(): Promise<void> {
    this.changeView({ items: [], total: 0, badges: null, badgesErrorCode: null });
    return this.read(false, true);
  }

  refresh(): Promise<void> {
    return this.read(true, true);
  }

  setKind(kind: PendingKind): Promise<void> {
    this.changeView({ kind, page: 1, items: [], total: 0 });
    return this.read(false, false);
  }

  setPage(page: number): Promise<void> {
    this.changeView({ page: Math.max(1, page) });
    return this.read(true, false);
  }

  setAgentId(agentId: string | null): Promise<void> {
    this.publish({ agentId, page: 1 });
    return this.load();
  }

  async respond(
    interactionId: string, response: Record<string, unknown>, idempotencyKey: string
  ): Promise<void> {
    const question = this.state.items.find(
      (item) => item.kind === 'HUMAN' && item.interaction_id === interactionId
    );
    if (question?.kind !== 'HUMAN') return;
    const body = JSON.stringify(response);
    const previous = this.attempts.get(interactionId);
    const phase = this.state.submissions.get(interactionId)?.phase;
    if (phase === 'ANSWERED' || (phase === 'SUBMITTING' && previous?.body === body)) return;
    const key = previous?.body === body ? previous.key : idempotencyKey;
    const attempt = { body, key };
    this.attempts.set(interactionId, attempt);
    this.setSubmission(interactionId, { phase: 'SUBMITTING' });
    try {
      const receipt = await this.port.respondHuman(interactionId, response, { idempotencyKey: key });
      if (attempt !== this.attempts.get(interactionId)) return;
      if (receipt.interaction_id !== interactionId || receipt.execution_id !== question.execution_id ||
          receipt.status !== 'RESOLVED' || receipt.execution_status !== 'QUEUED') {
        this.setSubmission(interactionId, { phase: 'ERROR', errorCode: 'UNKNOWN' });
        return;
      }
    } catch (error) {
      if (attempt !== this.attempts.get(interactionId)) return;
      if (this.revoke(taskCenterErrorCode(error), false)) return;
      this.setSubmission(interactionId, { phase: 'ERROR', errorCode: errorCodeOf(error) });
      return;
    }
    this.attempts.delete(interactionId);
    this.setSubmission(interactionId, { phase: 'ANSWERED' });
    // 同轮回执共用一次校准。已发出的旧读不能覆盖更新的成功回执。
    const current = this.epoch;
    this.pendingRefresh ??= Promise.resolve().then(() => {
      if (current === this.epoch) return this.refresh();
    });
    await this.pendingRefresh;
  }

  invalidate(): void {
    this.epoch += 1;
    this.attempts.clear();
    this.pendingRefresh = null;
    this.state = emptyPendingState();
  }

  dispose(): void {
    this.invalidate();
    this.listeners.clear();
  }
}

function errorCodeOf(error: unknown): string {
  const code = taskCenterErrorCode(error);
  if (code !== 'UNKNOWN') return code;
  return error && typeof error === 'object' && 'code' in error && typeof error.code === 'string'
    ? error.code : code;
}
