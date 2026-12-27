/**
 * 待处理视图的状态（TASK-028）：HUMAN 与 NEEDS_ATTENTION 同一次服务端分页，
 * 回答 Human 提问后刷新 pending + badges，失败时保留当前内容并给出可重试的错误。
 *
 * 幂等键在一次提交内保持不变：重试同一次回答必须复用同一个 key，否则服务端会把
 * 它当成第二次回答（`human-respond` 台账按 key + 指纹判定重放）。
 */
import type {
  PendingItem,
  PendingPage,
  TaskCenterBadges,
  TaskCenterClient
} from '../types';

export type PendingPhase = 'IDLE' | 'LOADING' | 'READY' | 'ERROR';
export type PendingKind = 'HUMAN' | 'NEEDS_ATTENTION' | null;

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
  /** 正在提交的 interaction（用于禁用按钮并保留幂等键）。 */
  submitting: string | null;
  submitErrorCode: string | null;
  /** 最近一次成功回答的 interaction：面板据此给出"已回答"反馈。 */
  answered: string | null;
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
    submitting: null,
    submitErrorCode: null,
    answered: null
  };
}

export function createPendingController(deps: { port: PendingPort }): PendingController {
  return new PendingRequests(deps.port);
}

class PendingRequests implements PendingController {
  private state = emptyPendingState();
  private readonly listeners = new Set<(state: PendingState) => void>();
  private epoch = 0;
  private attempt: { interactionId: string; body: string; key: string } | null = null;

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
        page: page.page,
        pageSize: page.page_size,
        total: page.total,
        errorCode: null
      });
    } catch (error) {
      if (current === this.epoch) this.publish({ phase: 'ERROR', errorCode: errorCodeOf(error) });
    }
  }

  private async readBadges(current: number): Promise<void> {
    try {
      const badges = await this.port.getBadges({ agent_id: this.state.agentId ?? undefined });
      if (current === this.epoch) this.publish({ badges, badgesErrorCode: null });
    } catch (error) {
      if (current === this.epoch) this.publish({ badgesErrorCode: errorCodeOf(error) });
    }
  }

  private async read(keepContent: boolean, withBadges: boolean): Promise<void> {
    const current = ++this.epoch;
    this.publish({
      phase: keepContent && this.state.items.length > 0 ? this.state.phase : 'LOADING',
      errorCode: keepContent ? this.state.errorCode : null,
      submitting: null
    });
    await Promise.all([this.readList(current), withBadges && this.readBadges(current)]);
  }

  load(): Promise<void> {
    this.attempt = null;
    this.publish({
      items: [], total: 0, badges: null, badgesErrorCode: null, submitErrorCode: null, answered: null
    });
    return this.read(false, true);
  }

  refresh(): Promise<void> {
    return this.read(true, true);
  }

  setKind(kind: PendingKind): Promise<void> {
    this.publish({ kind, page: 1, items: [], total: 0, submitErrorCode: null, answered: null });
    return this.read(false, false);
  }

  setPage(page: number): Promise<void> {
    this.publish({ page: Math.max(1, page), submitErrorCode: null, answered: null });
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
    const current = this.epoch;
    const body = JSON.stringify(response);
    const previous = this.attempt;
    const key = previous?.interactionId === interactionId && previous.body === body
      ? previous.key : idempotencyKey;
    const attempt = { interactionId, body, key };
    this.attempt = attempt;
    this.publish({ submitting: interactionId, submitErrorCode: null, answered: null });
    try {
      const receipt = await this.port.respondHuman(interactionId, response, { idempotencyKey: key });
      if (current !== this.epoch || attempt !== this.attempt) return;
      if (receipt.interaction_id !== interactionId || receipt.execution_id !== question.execution_id ||
          receipt.status !== 'RESOLVED' || receipt.execution_status !== 'QUEUED') {
        this.publish({ submitting: null, submitErrorCode: 'UNKNOWN' });
        return;
      }
    } catch (error) {
      if (current !== this.epoch || attempt !== this.attempt) return;
      this.publish({ submitting: null, submitErrorCode: errorCodeOf(error) });
      return;
    }
    this.attempt = null;
    this.publish({ submitting: null, answered: interactionId, submitErrorCode: null });
    await this.refresh();
  }

  invalidate(): void {
    this.epoch += 1;
    this.attempt = null;
    this.state = emptyPendingState();
  }

  dispose(): void {
    this.invalidate();
    this.listeners.clear();
  }
}

function errorCodeOf(error: unknown): string {
  if (
    typeof error === 'object' &&
    error !== null &&
    'code' in error &&
    typeof (error as { code: unknown }).code === 'string'
  ) {
    return (error as { code: string }).code;
  }
  return 'UNKNOWN';
}
