/** 当前身份与连接代次共同约束通知。live 先等 ready，再用 REST 校准保留窗口。
 * 仅有界暂存增量，未读总数、逐条回执和附件访问均以服务端事实为准。 */
import { useCallback, useEffect, useMemo, useSyncExternalStore } from 'react';

import {
  isWebchatStreamAuthError,
  type NotificationStreamHandle,
  type NotificationStreamPort
} from '../services/notificationStream';
import { isWebchatAuthError, webchatErrorCode } from '../services/webchatApi';
import type {
  WebchatAttachment,
  WebchatAttachmentQuery,
  WebchatClient,
  WebchatClientLimits,
  WebchatHistoryMessage,
  WebchatNotification,
  WebchatNotificationPage,
  WebchatNotificationQuery,
  WebchatNotificationReadReceipt,
  WebchatRequestOptions
} from '../types';
import type { ChatAuthController } from './useChatAuth';
import type { ClientConfigController } from './useClientConfig';

/** 轮询间隔的固定比例抖动（design backend §3.7「实际轮询加固定比例抖动」）：±20%。 */
export const NOTIFICATION_POLL_JITTER_RATIO = 0.2;

/** 后端分页上限（`muad_contracts.MAX_PAGE_SIZE`）：投影页大小不得超过它。 */
export const NOTIFICATION_MAX_PAGE_SIZE = 100;

/** 可内联预览的媒体类型白名单（栅格图片）：与 TASK-055 服务端 `inline` 白名单同口径。 */
export const PREVIEWABLE_MEDIA_TYPES: readonly string[] = [
  'image/png',
  'image/jpeg',
  'image/gif',
  'image/webp'
];

/** 面板/通知的加载态：首次成功前不展示列表，失败保留已有结果。 */
export type NotificationLoadState = 'idle' | 'loading' | 'ready' | 'failed';

/** 本地边界失败码（不是服务端目录码，也不回落猜测默认）。 */
export type NotificationErrorCode =
  | 'NOTIFICATIONS_NOT_READY'
  | 'POLL_INTERVAL_INVALID'
  | 'PAGE_SIZE_INVALID'
  | 'NOTIFICATION_REQUIRED'
  | 'NOTIFICATION_PAGE_INVALID'
  | 'NOTIFICATION_UNKNOWN'
  | 'ATTACHMENT_NOT_PREVIEWABLE';

/** 本地前置校验失败：稳定码 + 无 HTTP 副作用。 */
export class NotificationStateError extends Error {
  readonly code: NotificationErrorCode;

  constructor(code: NotificationErrorCode) {
    super(code);
    this.name = 'NotificationStateError';
    this.code = code;
  }
}

/** 抖动后的轮询间隔：`pollSec` 只来自 API-19 投影；非法值显式失败，不回落猜测默认。 */
export function notificationPollDelayMs(pollSec: number, random: number): number {
  if (typeof pollSec !== 'number' || !Number.isFinite(pollSec) || pollSec <= 0) {
    throw new NotificationStateError('POLL_INTERVAL_INVALID');
  }
  const unit =
    typeof random === 'number' && Number.isFinite(random) ? Math.min(Math.max(random, 0), 1) : 0;
  const factor = 1 - NOTIFICATION_POLL_JITTER_RATIO + 2 * NOTIFICATION_POLL_JITTER_RATIO * unit;
  return Math.round(pollSec * 1000 * factor);
}

/** 通知页大小：只取 API-19 投影且不超过后端分页上限；非法值显式失败，不回落猜测默认。 */
export function notificationPageSize(limits: WebchatClientLimits): number {
  const value = limits.history_page_size;
  if (
    typeof value !== 'number' ||
    !Number.isInteger(value) ||
    value < 1 ||
    value > NOTIFICATION_MAX_PAGE_SIZE
  ) {
    throw new NotificationStateError('PAGE_SIZE_INVALID');
  }
  return value;
}

/** 未读徽标：只吃服务端权威计数；缺省/非法/非正数一律 0（不显示徽标，不伪造未读）。 */
export function unreadBadgeCount(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

/**
 * 合并增量条目：按 `id` 去重、同一 id 用最新服务端事实覆盖、按 `seq` 升序。
 * 有界集合先丢最旧的**已读**条目（未读事实不因展示上界丢失），仍超界才丢最旧未读。
 */
export function mergeNotificationItems(
  existing: readonly WebchatNotification[],
  incoming: readonly WebchatNotification[],
  maxItems: number
): WebchatNotification[] {
  const byId = new Map<string, WebchatNotification>();
  for (const item of [...existing, ...incoming]) {
    const previous = byId.get(item.id);
    byId.set(item.id, previous === undefined ? item : { ...item, read_at: item.read_at ?? previous.read_at });
  }
  const merged = [...byId.values()].sort((left, right) => left.seq - right.seq);
  if (maxItems <= 0 || merged.length <= maxItems) return merged;
  const dropOrder = [...merged].sort(
    (left, right) =>
      Number(left.read_at === null) - Number(right.read_at === null) || left.seq - right.seq
  );
  const dropped = new Set(dropOrder.slice(0, merged.length - maxItems).map((item) => item.id));
  return merged.filter((item) => !dropped.has(item.id));
}

/** 按会话未读：只由服务端通知行的 `read_at === null` 聚合（不按重放帧累加、不本地自增）。 */
export function unreadByConversation(
  items: readonly WebchatNotification[]
): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const item of items) {
    if (item.read_at !== null) continue;
    counts[item.conversation_id] = (counts[item.conversation_id] ?? 0) + 1;
  }
  return counts;
}

/** 展示顺序：按服务端 `seq` 倒序（最新在前），不按时间重排、不按下标决定。 */
export function notificationDisplayOrder(
  items: readonly WebchatNotification[]
): WebchatNotification[] {
  return [...items].sort((left, right) => right.seq - left.seq);
}

/** 预览资格：可用 ∧ `IMAGE` ∧ 白名单栅格图片；失效附件与其它类型一律不预览。 */
export function canPreviewAttachment(attachment: WebchatAttachment): boolean {
  return (
    attachment.available === true &&
    attachment.kind === 'IMAGE' &&
    PREVIEWABLE_MEDIA_TYPES.includes(attachment.media_type)
  );
}

/** 通知端口：只取 API-11 与授权下载面的三个方法（结构上没有任何写消息/认证能力）。 */
export interface NotificationClientPort {
  notifications(
    query?: WebchatNotificationQuery,
    options?: WebchatRequestOptions
  ): Promise<WebchatNotificationPage>;
  read(
    notificationId: string,
    options?: WebchatRequestOptions
  ): Promise<WebchatNotificationReadReceipt>;
  download(
    artifactId: string,
    query: WebchatAttachmentQuery,
    options?: WebchatRequestOptions
  ): Promise<Blob>;
}

/** 轮询配置端口：`ClientConfigService`/`ClientConfigController` 结构满足（间隔只来自投影）。 */
export interface NotificationPollingConfigPort {
  ready(): boolean;
  limits(): WebchatClientLimits;
}

/** 身份端口：`ChatAuthenticationService`/`ChatAuthController` 结构满足。 */
export interface NotificationsIdentityPort {
  registerIdentityCleanup(cleanup: () => void): () => void;
  trackObjectUrl(url: string): void;
  identitySignal(): AbortSignal;
}

/** 定时器端口：可注入以便确定性驱动与统一取消（不散落 `setInterval`）。 */
export interface NotificationTimers {
  setTimeout(handler: () => void, delayMs: number): number;
  clearTimeout(handle: number): void;
}

/** 页面可见性端口：隐藏页暂停常规轮询，回前台立即同步。 */
export interface NotificationVisibilityPort {
  hidden(): boolean;
  subscribe(listener: () => void): () => void;
}

/** Blob URL 端口：创建/撤销预览 URL（默认 `URL.createObjectURL`/`URL.revokeObjectURL`）。 */
export interface NotificationObjectUrlPort {
  createObjectUrl(blob: Blob): string;
  revokeObjectUrl(url: string): void;
}

/** 回前台同步端口：通知由本控制器同步，会话索引由页面端口刷新（TASK-078 控制器）。 */
export interface NotificationActivityPort {
  foreground(): void;
}

/** 通知流端口由 `services/notificationStream.ts` 定义；这里只做类型透传，避免两处形状漂移。 */
export type {
  NotificationStreamHandle,
  NotificationStreamHandlers,
  NotificationStreamPort
} from '../services/notificationStream';

/** 当前预览：只持有授权下载面创建的 Blob URL。 */
export interface NotificationPreviewState {
  artifactId: string;
  url: string;
}

interface NotificationReadOptions extends WebchatRequestOptions {
  canRead?: () => boolean;
}

interface ConversationReadOptions extends WebchatRequestOptions {
  messages: readonly WebchatHistoryMessage[];
  activeRunId: string | null;
  canRead: () => boolean;
}

export interface NotificationSnapshot {
  /** 仅已核对本代保留窗口、可安全自动标读时为真。 */
  synchronized: boolean;
  loadState: NotificationLoadState;
  items: readonly WebchatNotification[];
  /** 服务端权威未读总数（API-11 `unread_count`）。 */
  unreadCount: number;
  /** 按会话未读（服务端 `read_at === null` 聚合）：直接喂 TASK-079 的侧栏接缝。 */
  unreadByConversation: Readonly<Record<string, number>>;
  /** 增量游标（服务端 `next_seq`）：下一次增量读取的起点。 */
  cursor: number;
  /** 最近一次同步/标读的稳定目录码；成功为 null。 */
  errorCode: string | null;
  /** 常规轮询是否在运行（隐藏页/认证失效/未启动时为 false）。 */
  polling: boolean;
  preview: NotificationPreviewState | null;
}

export interface NotificationController {
  snapshot(): NotificationSnapshot;
  subscribe(listener: () => void): () => void;
  start(): void;
  stop(): void;
  /** 立即增量同步一次（前台同步/显式重试）；失败只留稳定码，不抛出。 */
  sync(options?: WebchatRequestOptions): Promise<NotificationSnapshot>;
  retry(options?: WebchatRequestOptions): Promise<NotificationSnapshot>;
  /** 显式标记单条已读（唯一写入口）；本地前置失败显式抛出且零请求。 */
  markRead(
    notificationId: string,
    options?: WebchatRequestOptions
  ): Promise<NotificationSnapshot>;
  /** 只标读本次消息线程已展示的回复。 */
  markConversationRead(
    conversationId: string,
    options: ConversationReadOptions
  ): Promise<NotificationSnapshot>;
  /** 经授权下载面预览白名单图片；本地拒绝显式抛出，请求失败返回 null 并留稳定码。 */
  openPreview(
    attachment: WebchatAttachment,
    conversationId: string,
    options?: WebchatRequestOptions
  ): Promise<NotificationPreviewState | null>;
  closePreview(): void;
  /** 身份边界清场：停轮询、清条目/游标/未读/预览并撤销 Blob URL。 */
  reset(): void;
  dispose(): void;
}

export interface NotificationControllerDeps {
  client: NotificationClientPort;
  config: NotificationPollingConfigPort;
  identity: NotificationsIdentityPort;
  /** 展示缓存上界（页面持有，不是后端投影字段）。 */
  maxItems: number;
  timers?: NotificationTimers;
  visibility?: NotificationVisibilityPort;
  preview?: NotificationObjectUrlPort;
  activity?: NotificationActivityPort;
  stream?: NotificationStreamPort;
  /** 本地动作失败上报端口（绝不静默）；失败端口自身抛错不影响状态机。 */
  onFailure?: (error: unknown) => void;
  random?: () => number;
}

interface NotificationCore {
  loadState: NotificationLoadState;
  items: WebchatNotification[];
  unreadCount: number;
  cursor: number;
  errorCode: string | null;
  preview: NotificationPreviewState | null;
}

type NotificationPhase = 'stopped' | 'opening' | 'calibrating' | 'live' | 'draining' | 'polling';

interface NotificationFrame {
  item: WebchatNotification;
  unread: number;
}

interface NotificationRound {
  phase: NotificationPhase;
  abort: AbortController;
  handle: NotificationStreamHandle | null;
  inFlight: Promise<void> | null;
  buffer: Map<number, NotificationFrame>;
}

interface NotificationRuntime {
  deps: NotificationControllerDeps;
  timers: NotificationTimers;
  visibility: NotificationVisibilityPort;
  preview: NotificationObjectUrlPort;
  random: () => number;
  core: NotificationCore;
  listeners: Set<() => void>;
  cached: NotificationSnapshot | null;
  refresh: boolean;
  retryAt: number;
  timer: number | null;
  started: boolean;
  caughtUp: boolean;
  previewEpoch: number;
  urls: Set<string>;
  reading: Set<string>;
  visibilityOff: (() => void) | null;
  round: NotificationRound;
}

/** 默认定时器端口（惰性取值：模块加载不触碰浏览器全局）。 */
function defaultTimers(): NotificationTimers {
  return {
    setTimeout: (handler, delayMs) => globalThis.setTimeout(handler, delayMs),
    clearTimeout: (handle) => {
      globalThis.clearTimeout(handle);
    }
  };
}

/** 默认可见性端口：`document.visibilityState` + `visibilitychange`（宿主可注入替代实现）。 */
function defaultVisibility(): NotificationVisibilityPort {
  return {
    hidden: () => typeof document !== 'undefined' && document.visibilityState === 'hidden',
    subscribe: (listener) => {
      if (typeof document === 'undefined') return () => {};
      document.addEventListener('visibilitychange', listener);
      return () => {
        document.removeEventListener('visibilitychange', listener);
      };
    }
  };
}

/** 默认 Blob URL 端口（惰性取值）。 */
function defaultObjectUrls(): NotificationObjectUrlPort {
  return {
    createObjectUrl: (blob) => URL.createObjectURL(blob),
    revokeObjectUrl: (url) => {
      URL.revokeObjectURL(url);
    }
  };
}

/** 快照按引用缓存：`useSyncExternalStore` 要求同一状态返回同一对象。 */
function currentSnapshot(runtime: NotificationRuntime): NotificationSnapshot {
  if (runtime.cached !== null) return runtime.cached;
  const { core } = runtime;
  runtime.cached = {
    synchronized: runtime.caughtUp && (runtime.round.phase === 'live' || runtime.round.phase === 'polling'),
    loadState: core.loadState,
    items: [...core.items],
    unreadCount: core.unreadCount,
    unreadByConversation: unreadByConversation(core.items),
    cursor: core.cursor,
    errorCode: core.errorCode,
    polling: runtime.round.phase === 'polling',
    preview: core.preview
  };
  return runtime.cached;
}

function emit(runtime: NotificationRuntime): void {
  runtime.cached = null;
  currentSnapshot(runtime);
  for (const listener of [...runtime.listeners]) listener();
}

function reportFailure(runtime: NotificationRuntime, error: unknown): void {
  runtime.deps.onFailure?.(error);
}

/** 清掉待执行定时器（暂停/停轮询/立即同步前调用）。 */
function clearTimer(runtime: NotificationRuntime): void {
  if (runtime.timer === null) return;
  runtime.timers.clearTimeout(runtime.timer);
  runtime.timer = null;
}

/** 撤销并清空所有本身份创建的预览 Blob URL（关闭/替换/身份边界/卸载共用）。 */
function releaseUrls(runtime: NotificationRuntime): void {
  runtime.core.preview = null;
  const urls = [...runtime.urls];
  runtime.urls.clear();
  for (const url of urls) runtime.preview.revokeObjectUrl(url);
}

function newRound(phase: NotificationPhase): NotificationRound {
  return { phase, abort: new AbortController(), handle: null, inFlight: null, buffer: new Map() };
}

/** 先换代，再关旧流。即使 close 同步回调、旧页迟到，也不能改写新一代。 */
function replaceRound(runtime: NotificationRuntime, phase: NotificationPhase): NotificationRound {
  const old = runtime.round;
  const round = newRound(phase);
  runtime.round = round;
  clearTimer(runtime);
  old.abort.abort();
  old.handle?.close();
  runtime.caughtUp = false;
  emit(runtime);
  return round;
}

function stopLoop(runtime: NotificationRuntime): void {
  runtime.started = false;
  runtime.visibilityOff?.();
  runtime.visibilityOff = null;
  runtime.retryAt = 0;
  runtime.reading = new Set();
  runtime.refresh = false;
  replaceRound(runtime, 'stopped');
}

function applyFailure(runtime: NotificationRuntime, error: unknown): void {
  const { core } = runtime;
  core.errorCode = error instanceof NotificationStateError ? error.code : webchatErrorCode(error);
  if (core.loadState !== 'ready') core.loadState = 'failed';
  if (isWebchatAuthError(error)) stopLoop(runtime);
  else emit(runtime);
}

function active(runtime: NotificationRuntime, round: NotificationRound): boolean {
  return runtime.round === round && !runtime.visibility.hidden();
}

function pollDelay(runtime: NotificationRuntime): number {
  return notificationPollDelayMs(runtime.deps.config.limits().notification_poll_sec, runtime.random());
}

/** 就绪超时、降级轮询、流重试共用唯一的定时器。 */
function schedule(runtime: NotificationRuntime, action: () => void, immediate = false): void {
  const round = runtime.round;
  if (!runtime.started || !active(runtime, round)) return;
  clearTimer(runtime);
  runtime.timer = runtime.timers.setTimeout(() => {
    if (round !== runtime.round) return;
    runtime.timer = null;
    if (runtime.visibility.hidden()) replaceRound(runtime, 'stopped');
    else action();
  }, immediate ? 0 : pollDelay(runtime));
}

function applyLive(runtime: NotificationRuntime, frame: NotificationFrame): void {
  const { core } = runtime;
  if (frame.item.seq <= core.cursor) return;
  core.items = mergeNotificationItems(core.items, [frame.item], runtime.deps.maxItems);
  core.cursor = frame.item.seq;
  core.unreadCount = unreadBadgeCount(frame.unread);
}

/** 软删允许跳号。扫描进展、页边界和总数必须由 Owner 证明。 */
function validatePage(page: WebchatNotificationPage, from: number, minimum: number): void {
  const { through_seq: through, next_seq: next, unread_count: unread } = page;
  if (
    ![through, next, unread].every(Number.isSafeInteger) || unread < 0 ||
    through < minimum || next > through || next < from || (next === from && next < through) ||
    page.items.some(item => !Number.isSafeInteger(item.seq) || item.seq <= from || item.seq > next)
  ) throw new NotificationStateError('NOTIFICATION_PAGE_INVALID');
}

/** 本轮先构造完整的有界窗口，覆盖首个水位后才可据缺席删除旧行。 */
async function fetchWindow(
  runtime: NotificationRuntime, round: NotificationRound, options?: WebchatRequestOptions
): Promise<void> {
  const { core, deps } = runtime;
  const replace = round.phase === 'calibrating' || (round.phase === 'polling' && !!deps.stream);
  let cursor = replace && core.items.length ? core.items[0].seq - 1 : core.cursor;
  const signal = AbortSignal.any([
    round.abort.signal, deps.identity.identitySignal(), ...(options?.signal ? [options.signal] : [])
  ]);
  let target: number | null = null;
  let items: WebchatNotification[] = [];
  let page: WebchatNotificationPage;
  do {
    page = await runtime.deps.client.notifications({
      page: 1, page_size: notificationPageSize(deps.config.limits()), after_seq: cursor
    }, { signal });
    if (!active(runtime, round) || signal.aborted) return;
    if (runtime.reading.size || runtime.refresh) {
      runtime.refresh = true;
      return;
    }
    validatePage(page, cursor, target ?? core.cursor);
    target ??= page.through_seq;
    items = mergeNotificationItems(items, page.items, deps.maxItems);
    cursor = page.next_seq;
  } while (replace && cursor < target);
  if (cursor < core.cursor) return;
  if (replace) {
    const present = new Set(items.map(item => item.id));
    core.items = core.items.filter(item => present.has(item.id));
  }
  core.items = mergeNotificationItems(core.items, items, deps.maxItems);
  core.cursor = cursor;
  core.unreadCount = unreadBadgeCount(page.unread_count);
  core.loadState = 'ready';
  core.errorCode = null;
  runtime.caughtUp = replace || cursor >= page.through_seq;
  if (round.phase === 'calibrating') round.phase = 'live';
  for (const frame of [...round.buffer.values()].sort((a,b) => a.item.seq - b.item.seq)) {
    applyLive(runtime, frame);
  }
  round.buffer.clear();
  emit(runtime);
}

async function runSync(
  runtime: NotificationRuntime, round: NotificationRound, options?: WebchatRequestOptions
): Promise<void> {
  try {
    await fetchWindow(runtime, round, options);
  } catch (error) {
    if (!active(runtime, round)) return;
    applyFailure(runtime, error);
    if (active(runtime, round) && round.phase === 'calibrating') fallback(runtime, false);
  } finally {
    round.inFlight = null;
  }
  // 先发的页不能覆盖后到的写回执。所有写完成后至多补一轮。
  if (runtime.refresh && !runtime.reading.size && active(runtime, round)) await syncOnce(runtime);
}

async function syncOnce(
  runtime: NotificationRuntime,
  options?: WebchatRequestOptions
): Promise<NotificationSnapshot> {
  if (!runtime.deps.config.ready()) {
    runtime.core.errorCode = 'NOTIFICATIONS_NOT_READY';
    emit(runtime);
    return currentSnapshot(runtime);
  }
  const round = runtime.round;
  if (!active(runtime, round) || round.phase === 'opening' || round.phase === 'draining') {
    return currentSnapshot(runtime);
  }
  if (!round.inFlight && !runtime.reading.size) {
    runtime.refresh = false;
    round.inFlight = runSync(runtime, round, options);
    if (runtime.core.loadState === 'idle') {
      runtime.core.loadState = 'loading';
      emit(runtime);
    }
  }
  await round.inFlight;
  return currentSnapshot(runtime);
}

/** 无流端口按原增量游标轮询。流暂不可用时重核保留窗口，然后仅重试订阅。 */
async function poll(runtime: NotificationRuntime): Promise<void> {
  const round = runtime.round;
  await syncOnce(runtime);
  if (!active(runtime, round)) return;
  if (runtime.deps.stream) schedule(runtime, () => openStream(runtime));
  else schedule(runtime, () => void poll(runtime), !runtime.core.errorCode && !runtime.caughtUp);
}

function fallback(runtime: NotificationRuntime, readNow: boolean): void {
  replaceRound(runtime, 'polling');
  if (readNow) void poll(runtime);
  else schedule(runtime, () => openStream(runtime));
}

function streamFailed(runtime: NotificationRuntime, round: NotificationRound, error?: unknown): void {
  if (!active(runtime, round)) return;
  if (isWebchatStreamAuthError(error) || isWebchatAuthError(error)) {
    resetRuntime(runtime);
    return;
  }
  const invalidatedWrite = round.phase === 'live' && runtime.reading.size > 0;
  if (round.phase === 'opening' || (Date.now() < runtime.retryAt && !invalidatedWrite)) {
    fallback(runtime, true);
    return;
  }
  runtime.retryAt = Date.now() + pollDelay(runtime);
  // 单笔写回执仍在路上时即可重建。多笔等最后一笔落定，避免一次写一次重连。
  if (runtime.reading.size > 1) replaceRound(runtime, 'draining');
  else openStream(runtime);
}

function receive(runtime: NotificationRuntime, round: NotificationRound, frame: NotificationFrame): void {
  if (!active(runtime, round)) return;
  if (round.phase === 'opening') return streamFailed(runtime, round);
  if (frame.item.seq <= runtime.core.cursor) return;
  if (round.phase === 'live') {
    applyLive(runtime, frame);
    emit(runtime);
    return;
  }
  const prior = round.buffer.get(frame.item.seq);
  if (round.phase !== 'calibrating' || (prior && prior.item.id !== frame.item.id) ||
      (!prior && round.buffer.size >= runtime.deps.maxItems)) {
    streamFailed(runtime, round, new NotificationStateError('NOTIFICATION_PAGE_INVALID'));
    return;
  }
  if (!prior) round.buffer.set(frame.item.seq, frame);
}

function openStream(runtime: NotificationRuntime): void {
  const stream = runtime.deps.stream;
  if (!runtime.started || runtime.visibility.hidden() || !stream) return;
  const round = replaceRound(runtime, 'opening');
  schedule(runtime, () => streamFailed(runtime, round));
  try {
    const handle = stream.open(runtime.core.cursor, {
      onReady: () => {
        if (!active(runtime, round)) return;
        if (round.phase !== 'opening') return streamFailed(runtime, round);
        clearTimer(runtime);
        round.phase = 'calibrating';
        void syncOnce(runtime);
      },
      onNotification: (item, unread) => receive(runtime, round, { item, unread }),
      onError: (error) => streamFailed(runtime, round, error)
    });
    if (active(runtime, round)) round.handle = handle;
    else handle.close();
  } catch (error) {
    streamFailed(runtime, round, error);
  }
}

function resume(runtime: NotificationRuntime): void {
  if (runtime.visibility.hidden()) return;
  if (runtime.deps.stream) openStream(runtime);
  else fallback(runtime, true);
}

function onVisibilityChange(runtime: NotificationRuntime): void {
  if (!runtime.started) return;
  if (runtime.visibility.hidden()) {
    replaceRound(runtime, 'stopped');
    return;
  }
  try {
    runtime.deps.activity?.foreground();
  } catch (error) {
    reportFailure(runtime, error);
  }
  resume(runtime);
}

function requireNotificationId(notificationId: string): string {
  const trimmed = notificationId.trim();
  if (!trimmed) throw new NotificationStateError('NOTIFICATION_REQUIRED');
  return trimmed;
}

function throwLocal(runtime: NotificationRuntime, code: NotificationErrorCode): never {
  const error = new NotificationStateError(code);
  reportFailure(runtime, error);
  throw error;
}

/** 已读回执落库事实：只改这一条的 `read_at`，未读总数仍由服务端重读结果决定。 */
function applyReadReceipt(
  runtime: NotificationRuntime,
  receipt: WebchatNotificationReadReceipt
): void {
  runtime.core.items = runtime.core.items.map((item) =>
    item.id === receipt.id ? { ...item, read_at: receipt.read_at } : item
  );
}

/** 点击与自动标读按精确 ID 认领。身份重置替换整份集合，迟到回执不能释放新主体的认领。 */
async function markItems(
  runtime: NotificationRuntime, ids: string[], options?: NotificationReadOptions
): Promise<NotificationSnapshot> {
  const { reading, deps } = runtime;
  const claimed = ids.filter(id => !reading.has(id));
  if (!claimed.length) return currentSnapshot(runtime);
  for (const id of claimed) reading.add(id);
  const signal = deps.identity.identitySignal();
  try {
    for (const id of claimed) {
      if (runtime.reading !== reading || signal.aborted || options?.signal?.aborted) break;
      if (options?.canRead && (!options.canRead() || runtime.visibility.hidden())) break;
      if (!runtime.core.items.some(item => item.id === id && item.read_at === null)) continue;
      try {
        const receipt = await deps.client.read(id, { signal: options?.signal ?? signal });
        if (runtime.reading !== reading || signal.aborted) break;
        if (receipt.id !== id || typeof receipt.read_at !== 'string' || !receipt.read_at) {
          throw new NotificationStateError('NOTIFICATION_UNKNOWN');
        }
        applyReadReceipt(runtime, receipt);
        runtime.refresh = true;
        emit(runtime);
      } catch (error) {
        if (runtime.reading !== reading || signal.aborted) break;
        applyFailure(runtime, error);
        reportFailure(runtime, error);
        if (isWebchatAuthError(error)) break;
      }
    }
  } finally {
    for (const id of claimed) reading.delete(id);
  }
  if (runtime.reading === reading && !reading.size && !signal.aborted && !runtime.visibility.hidden()) {
    if (runtime.round.phase === 'draining') openStream(runtime);
    else if (runtime.refresh || runtime.round.phase === 'calibrating') await syncOnce(runtime);
  }
  return currentSnapshot(runtime);
}

async function markReadOnce(
  runtime: NotificationRuntime, notificationId: string, options?: WebchatRequestOptions
): Promise<NotificationSnapshot> {
  const id = requireNotificationId(notificationId);
  const item = runtime.core.items.find(entry => entry.id === id);
  if (!item) throwLocal(runtime, 'NOTIFICATION_UNKNOWN');
  if (item.read_at !== null) return currentSnapshot(runtime);
  return markItems(runtime, [id], options);
}

async function markConversationReadOnce(
  runtime: NotificationRuntime, conversationId: string, options: ConversationReadOptions
): Promise<NotificationSnapshot> {
  const target = conversationId.trim();
  if (!target) throwLocal(runtime, 'NOTIFICATION_REQUIRED');
  const items = runtime.core.items.filter(item => item.conversation_id === target);
  const prompts = new Set(items.filter(item => item.kind === 'RUN_WAITING_INPUT').map(item => item.event_id));
  const events = new Map<string, string>();
  const answered = new Set<string>();
  for (const message of options.messages) {
    if (message.role !== 'ASSISTANT' || (!message.text && !message.attachments.length)) continue;
    events.set(message.event_id, message.run_id);
    if (message.run_id !== options.activeRunId && !prompts.has(message.event_id)) {
      answered.add(message.run_id);
    }
  }
  // 任务回执引用内部事件，只能在任务结果链接实际可见后按通知 ID 标读。
  const ids = items.filter(item => item.read_at === null && (item.kind === 'RUN_COMPLETED'
    ? answered.has(item.run_id)
    : item.kind === 'RUN_WAITING_INPUT' && item.event_id !== null && events.get(item.event_id) === item.run_id
  )).map(item => item.id);
  return markItems(runtime, ids, options);
}

async function openPreviewOnce(
  runtime: NotificationRuntime,
  attachment: WebchatAttachment,
  conversationId: string,
  options?: WebchatRequestOptions
): Promise<NotificationPreviewState | null> {
  if (!canPreviewAttachment(attachment)) throwLocal(runtime, 'ATTACHMENT_NOT_PREVIEWABLE');
  const epoch = (runtime.previewEpoch += 1);
  try {
    const blob = await runtime.deps.client.download(
      attachment.artifact_id,
      { conversationId, checksum: attachment.checksum },
      { signal: options?.signal ?? runtime.deps.identity.identitySignal() }
    );
    const url = runtime.preview.createObjectUrl(blob);
    if (epoch !== runtime.previewEpoch) {
      runtime.preview.revokeObjectUrl(url);
      return null;
    }
    runtime.deps.identity.trackObjectUrl(url);
    releaseUrls(runtime);
    runtime.core.preview = { artifactId: attachment.artifact_id, url };
    runtime.urls.add(url);
    emit(runtime);
    return runtime.core.preview;
  } catch (error) {
    if (epoch !== runtime.previewEpoch) return null;
    applyFailure(runtime, error);
    reportFailure(runtime, error);
    return null;
  }
}

function resetRuntime(runtime: NotificationRuntime): void {
  stopLoop(runtime);
  runtime.previewEpoch += 1;
  releaseUrls(runtime);
  runtime.core.items = [];
  runtime.core.cursor = 0;
  runtime.core.unreadCount = 0;
  runtime.core.loadState = 'idle';
  runtime.core.errorCode = null;
  emit(runtime);
}

/** 构造运行时（含注入端口与全部内部状态）。 */
function createRuntime(deps: NotificationControllerDeps): NotificationRuntime {
  return {
    deps,
    timers: deps.timers ?? defaultTimers(),
    visibility: deps.visibility ?? defaultVisibility(),
    preview: deps.preview ?? defaultObjectUrls(),
    random: deps.random ?? (() => Math.random()),
    core: {
      loadState: 'idle',
      items: [],
      unreadCount: 0,
      cursor: 0,
      errorCode: null,
      preview: null
    },
    listeners: new Set(),
    cached: null,
    refresh: false,
    retryAt: 0,
    timer: null,
    started: false,
    caughtUp: false,
    previewEpoch: 0,
    urls: new Set(),
    reading: new Set(),
    visibilityOff: null,
    round: newRound('stopped')
  };
}

function startPolling(runtime: NotificationRuntime): void {
  if (runtime.started) return;
  if (!runtime.deps.config.ready()) {
    runtime.core.errorCode = 'NOTIFICATIONS_NOT_READY';
    emit(runtime);
    return;
  }
  runtime.started = true;
  runtime.visibilityOff = runtime.visibility.subscribe(() => onVisibilityChange(runtime));
  resume(runtime);
}

function closePreviewRuntime(runtime: NotificationRuntime): void {
  runtime.previewEpoch += 1;
  releaseUrls(runtime);
  emit(runtime);
}

function disposeRuntime(runtime: NotificationRuntime): void {
  resetRuntime(runtime);
  runtime.listeners.clear();
  runtime.cached = null;
}

/** 构造通知控制器：一个页面一个实例；定时器/可见性/Blob URL 端口可注入（确定性驱动）。 */
export function createNotificationController(
  deps: NotificationControllerDeps
): NotificationController {
  const runtime = createRuntime(deps);
  return {
    snapshot: () => currentSnapshot(runtime),
    subscribe(listener) {
      runtime.listeners.add(listener);
      return () => {
        runtime.listeners.delete(listener);
      };
    },
    start: () => startPolling(runtime),
    stop: () => stopLoop(runtime),
    sync: (options) => syncOnce(runtime, options),
    retry: (options) => syncOnce(runtime, options),
    markRead: (notificationId, options) => markReadOnce(runtime, notificationId, options),
    markConversationRead: (conversationId, options) =>
      markConversationReadOnce(runtime, conversationId, options),
    openPreview: (attachment, conversationId, options) =>
      openPreviewOnce(runtime, attachment, conversationId, options),
    closePreview: () => closePreviewRuntime(runtime),
    reset: () => resetRuntime(runtime),
    dispose: () => disposeRuntime(runtime)
  };
}

/**
 * 装配自检（编译期）：真实控制器必须结构满足本 hook 的端口，页面装配不再自造适配层。
 * 端口或控制器任一改动破坏接线时 `tsc --noEmit` 直接失败。
 */
export type NotificationsPortCompatibility = [
  ChatAuthController extends NotificationsIdentityPort ? true : never,
  WebchatClient extends NotificationClientPort ? true : never
];

/** 配置接缝自检（编译期）：轮询间隔只从投影控制器取（本任务在 `useClientConfig` 透出 `limits()`）。 */
export type NotificationsConfigCompatibility = ClientConfigController extends {
  ready: boolean;
  limits(): WebchatClientLimits;
}
  ? true
  : never;

/** hook 消费的配置控制器面：`ClientConfigController` 结构满足。 */
export interface NotificationsConfigPort {
  ready: boolean;
  limits(): WebchatClientLimits;
}

/** hook 暴露给面板/页面的控制器：动作都是即发即忘，失败经 `onFailure` 与快照 `errorCode` 上报。 */
export interface NotificationsController {
  snapshot: NotificationSnapshot;
  start(): void;
  sync(): void;
  retry(): void;
  markRead(notificationId: string): void;
  markConversationRead(conversationId: string, options: ConversationReadOptions): void;
  openPreview(attachment: WebchatAttachment, conversationId: string): void;
  closePreview(): void;
}

export interface NotificationsOptions {
  /** 展示缓存上界（页面持有，不是后端投影字段）。 */
  maxItems: number;
  activity?: NotificationActivityPort;
  onFailure?: (error: unknown) => void;
  /** 可见性端口（宿主/测试可注入）；缺省按 `document.visibilityState`。 */
  visibility?: NotificationVisibilityPort;
  /** SSE 通知流端口；缺省走有界轮询（测试/旧宿主）。 */
  stream?: NotificationStreamPort;
}

/** 点击处理器里的失败已由 `onFailure` 与快照 `errorCode` 上报，这里只兜住 rejection。 */
function fireAndForget(action: Promise<unknown>): void {
  action.catch(() => undefined);
}

/** 身份边界清场：退出/到期/撤销/冲突/切主体时复位控制器（清私有状态并撤销 Blob URL）。 */
function useNotificationIdentityCleanup(
  service: NotificationController,
  registerIdentityCleanup: (cleanup: () => void) => () => void
): void {
  useEffect(() => {
    const unregister = registerIdentityCleanup(() => {
      service.reset();
    });
    return () => {
      unregister();
    };
  }, [registerIdentityCleanup, service]);
}

/** 卸载释放：停轮询、注销可见性订阅并撤销预览 Blob URL。 */
function useNotificationDispose(service: NotificationController): void {
  useEffect(
    () => () => {
      service.dispose();
    },
    [service]
  );
}

/**
 * 一个页面一个控制器实例：`useMemo` 只依赖端口方法引用，并把身份边界清场与卸载释放挂在同一实例上。
 * 投影就绪与否参与依赖：就绪翻转时重建（尚未加载任何状态），不把旧投影的轮询参数留给新连接。
 */
function useNotificationService(
  client: NotificationClientPort,
  config: NotificationsConfigPort,
  auth: NotificationsIdentityPort,
  options: NotificationsOptions
): NotificationController {
  const { maxItems, activity, onFailure, visibility, stream } = options;
  const registerIdentityCleanup = auth.registerIdentityCleanup;
  const identitySignal = auth.identitySignal;
  const trackObjectUrl = auth.trackObjectUrl;
  const limits = config.limits;
  const ready = config.ready;
  const service = useMemo(
    () =>
      createNotificationController({
        client,
        config: { ready: () => ready, limits },
        identity: { registerIdentityCleanup, trackObjectUrl, identitySignal },
        maxItems,
        activity,
        onFailure,
        visibility,
        stream
      }),
    [
      client,
      ready,
      limits,
      registerIdentityCleanup,
      trackObjectUrl,
      identitySignal,
      maxItems,
      activity,
      onFailure,
      visibility,
      stream
    ]
  );
  useNotificationIdentityCleanup(service, registerIdentityCleanup);
  useNotificationDispose(service);
  return service;
}

/** 投影就绪后才启动轮询；就绪翻转/卸载都停轮询（重新就绪即重开，不带着旧参数继续跑）。 */
function useNotificationPolling(service: NotificationController, ready: boolean): void {
  useEffect(() => {
    if (!ready) return;
    service.start();
    return () => {
      service.stop();
    };
  }, [service, ready]);
}

/**
 * 绑定通知控制器与认证/配置控制器：`useSyncExternalStore` 直接读控制器快照，动作只经控制器；
 * 失败经 `onFailure` 与快照 `errorCode` 上报，点击处理器不产生未处理拒绝。
 */
export function useNotifications(
  client: NotificationClientPort,
  config: NotificationsConfigPort,
  auth: NotificationsIdentityPort,
  options: NotificationsOptions
): NotificationsController {
  const service = useNotificationService(client, config, auth, options);
  const snapshot = useSyncExternalStore(service.subscribe, service.snapshot, service.snapshot);
  useNotificationPolling(service, config.ready);

  const start = useCallback(() => service.start(), [service]);
  const sync = useCallback(() => {
    fireAndForget(service.sync());
  }, [service]);
  const retry = useCallback(() => {
    fireAndForget(service.retry());
  }, [service]);
  const markRead = useCallback(
    (notificationId: string) => {
      fireAndForget(service.markRead(notificationId));
    },
    [service]
  );
  const markConversationRead = useCallback(
    (conversationId: string, options: ConversationReadOptions) => {
      fireAndForget(service.markConversationRead(conversationId, options));
    },
    [service]
  );
  const openPreview = useCallback(
    (attachment: WebchatAttachment, conversationId: string) => {
      fireAndForget(service.openPreview(attachment, conversationId));
    },
    [service]
  );
  const closePreview = useCallback(() => service.closePreview(), [service]);

  return { snapshot, start, sync, retry, markRead, markConversationRead, openPreview, closePreview };
}
