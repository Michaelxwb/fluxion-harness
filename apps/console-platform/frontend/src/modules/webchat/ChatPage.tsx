/**
 * 独立 CHAT 路由的页面入口与完整装配（design frontend §3.2 页面与路由、§3.3 组件设计、
 * §3.5 状态与数据流；TASK-077 路由编排 + TASK-093 完整装配）。
 *
 * `/chat/:entryId?` 与 Console 管理面共用前端产物，但**不共用管理登录会话**：本文件不引用
 * `RequireAuth`/`RequireRole`/`AppLayout`，也不做任何登录跳转；认证只经 TASK-074 状态机
 * （`useChatAuth`），CHAT 上下文只由它在验证 `/me`/exchange 结果后写入 authScope，页面不读 Cookie、
 * 不拼装传输头、不写认证上下文。
 *
 * 加载顺序与错误面（逐级门控，前一级未就绪不发后一级请求）：
 *
 * 1. **认证**：挂载时探测 `/me`（singleflight）；未认证/到期/撤销显示 `TokenAccess`（TASK-075），
 *    用户粘贴管理员签发的 Token 后经 `exchangeToken` 换独立 CHAT 会话。
 * 2. **配置**：认证成功后才加载 API-19 投影（TASK-076），失败独立可重试；首次成功前不开放
 *    发送/上传/订阅。
 * 3. **入口/会话解析**：配置就绪后才按 URL 核验——API-05 只列当前用户获授权的入口，URL 入口
 *    必须在授权集合内（未授权显式提示，不回落其它入口）；`conversation` 查询参数经 API-15 核属
 *    后恢复所选会话（来源入口可不同，用户+Agent 由服务端核属），无参数展示新对话空态，
 *    非法标识显式失败，都不伪造成功。
 * 4. **工作区装配**：入口/会话核验落地后，在同一编排接缝上装配七个关注点——认证
 *    （`useChatAuth`）、配置（`useClientConfig`）、历史（`useConversations` + `useMessages`）、
 *    输入（`usePendingSend` + `ChatComposer`）、回复（`useRunEvents` + 流式正文）、控制
 *    （`createRunStopController`/`createConfirmationController` + `RunActions`/`ConfirmationCard`）、
 *    通知（`useNotifications` 的未读/自动已读；面板已移除）。控制器由页面持有（一个页面一个实例）：
 *    身份边界经真实 `registerIdentityCleanup` 清场，卸载时 `dispose()` 释放；页面不复制状态、
 *    不裸用传输、不落持久缓存、不持有任何后端默认值。
 *
 * URL 是选择的唯一来源：入口/会话都从路由参数解析，不依赖任何"最近会话"全局状态；页内切换由
 * TASK-078 控制器持有（点击历史只切视图），不反向触发重新解析。分页/上限等默认值一律来自 API-19
 * 投影与后端，页面只声明自己持有的缓存上界（暂存会话/Run/通知条数）。身份边界（退出/到期/撤销/
 * 冲突/切主体）由认证状态机经真实 `registerIdentityCleanup` 触发各控制器清场，边界之后完成的迟到
 * 响应按 epoch/generation fence，不复活旧主体的选择与正文。
 *
 * 展示组件只收 typed props 与事件；HTTP、Cookie、传输头都在 `services/` 与 `api/` 里。
 */

import { Avatar, Banner, Button, Empty, Modal, Spin, Typography } from '@douyinfe/semi-ui';
import { IconCustomerSupport } from '@douyinfe/semi-icons';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import type { RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import { useParams, useSearchParams } from 'react-router-dom';

import { newRequestId } from '../../api/client';
import { Tips } from '../../components/common/Tips';
import { ChatComposer } from './components/ChatComposer';
import {
  ConfirmationCard,
  confirmationExpired,
  createConfirmationController,
  isConfirmationFailureFinal,
  type ConfirmationController,
  type ConfirmationState
} from './components/ConfirmationCard';
import {
  ATTACHMENT_UNAVAILABLE,
  AttachmentUnavailableError,
  MESSAGE_ROLE_KEYS,
  MessageContent,
  MessageAttachmentCard,
  MessageThread,
  createAttachmentDownloader,
  messageClock
} from './components/MessageThread';
import {
  RunActions,
  RunStopRegion,
  createRunStopController,
  runActivityPhase,
  runStopView,
  type RunStopController,
  type RunStopState
} from './components/RunActions';
import { TokenAccess } from './components/TokenAccess';
import {
  DraftCard,
  IDLE_DRAFT_CONFIRM,
  createDraftConfirmController,
  type DraftConfirmationBinding,
  type DraftConfirmState
} from './components/DraftCard';
import { WebchatWorkspaceTabs } from './components/WebchatWorkspaceTabs';
import { useWorkspaceTabs } from './hooks/useWorkspaceTabs';
import { chatTabsVisible } from './workspaceTabs';
import { ChatThinking, thinkingAnchorOf } from './components/ChatThinking';
import { WebchatTaskCenterPage } from './task-center/TaskCenterPage';
import { WebchatShell } from './components/WebchatShell';
import { useChatAuth, type ChatAuthController } from './hooks/useChatAuth';
import { useClientConfig, type ClientConfigController } from './hooks/useClientConfig';
import { useConversations, type ConversationsController } from './hooks/useConversations';
import { useMessages, type MessagesController } from './hooks/useMessages';
import {
  useNotifications,
  type NotificationActivityPort,
  type NotificationStreamPort,
  type NotificationsController,
  type NotificationsOptions
} from './hooks/useNotifications';
import {
  pendingSendErrorKey,
  usePendingSend,
  type ComposerAttachmentPolicy,
  type PendingSendDeps,
  type PendingSendHookResult,
  type PendingSendLimitsPort,
  type PendingSendViewPort
} from './hooks/usePendingSend';
import { useRunClock } from './hooks/useRunClock';
import { useRunEvents, type RunEventsController } from './hooks/useRunEvents';
import { useSmoothStreamingText } from './hooks/useSmoothStreamingText';
import { createNotificationStreamPort } from './services/notificationStream';
import { createWebchatClient, webchatErrorCode } from './services/webchatApi';
import { createTaskCenterClient } from './services/taskCenterApi';
import type { ChatAuthenticationSnapshot, ChatIdentityCleanup } from './authenticationState';
import type { ClientConfigSnapshot } from './clientConfig';
import type { ConversationLimitsPort, ConversationSelectionSnapshot } from './conversationState';
import { isTerminalRunStatus, withoutPersistedReply } from './runState';
import type { ActiveRunState, RunConnectionSnapshot, StreamingReplyProps } from './runState';
import type {
  WebchatAttachment,
  WebchatClient,
  WebchatConversationDetail,
  WebchatConversationItem,
  WebchatEntry,
  WebchatEntryPage,
  WebchatMessageAccepted,
  WebchatRequestOptions,
  WebchatResumeReceipt,
  WebchatScheduleDraftReady
} from './types';

/** 本地稳定码：URL 里的会话标识非法（不是服务端目录码；不静默换成新会话）。 */
export const CONVERSATION_ID_INVALID = 'CONVERSATION_ID_INVALID';

/** 本地稳定码：URL 入口不在当前授权集合内。 */
export const ENTRY_UNAUTHORIZED = 'ENTRY_UNAUTHORIZED';

/** 页面持有的按会话暂存上界（页面缓存，不是后端配置投影字段）。 */
export const MAX_SCOPED_CONVERSATIONS = 8;

/** 页面持有的按会话 Run 状态上界（同上）。 */
export const MAX_SCOPED_RUNS = 4;

/** 页面持有的通知展示上界（同上）。 */
export const MAX_NOTIFICATION_ITEMS = 50;

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function trimmedOrNull(value: string | null | undefined): string | null {
  const trimmed = value?.trim() ?? '';
  return trimmed === '' ? null : trimmed;
}

function uuidOrNull(value: string | null): string | null {
  return value !== null && UUID_PATTERN.test(value) ? value : null;
}

/** URL 选择（design §3.5 `entry/conversation`）：入口原文交给授权集合核验，会话只认合法 UUID。 */
export interface ChatRouteSelection {
  entryId: string | null;
  conversationId: string | null;
  conversationParam: string | null;
}

/**
 * 解析路由参数：`:entryId` 与 `conversation` 查询参数是唯一来源。
 *
 * 空白视为缺省；其它查询参数不参与选择；重复参数取首个；非法会话标识保留原文事实
 * （`conversationParam`）供显式提示，同时不给服务端发无意义请求。
 */
export function parseChatRoute(
  rawEntryId: string | undefined,
  search: URLSearchParams | string
): ChatRouteSelection {
  const params = typeof search === 'string' ? new URLSearchParams(search) : search;
  const conversationParam = trimmedOrNull(params.get('conversation'));
  return {
    entryId: trimmedOrNull(rawEntryId),
    conversationParam,
    conversationId: uuidOrNull(conversationParam)
  };
}


/** 入口解析结论：`resolved` 之外都不是可进入状态，页面按结论给出显式提示。 */
export type ChatEntryOutcome = 'resolved' | 'unauthorized' | 'required' | 'empty';

export interface ChatEntryResolution {
  outcome: ChatEntryOutcome;
  entryId: string | null;
}

/**
 * 入口只在**当前授权集合**内落地：URL 入口未授权 → `unauthorized`（不回落其它入口）；
 * 无 URL 入口时只在"唯一授权入口"这一确定事实上落地，多入口 → `required`、无入口 → `empty`。
 */
export function resolveChatEntry(
  selection: ChatRouteSelection,
  entries: readonly WebchatEntry[]
): ChatEntryResolution {
  const requested = selection.entryId;
  if (requested !== null) {
    const match = entries.find((entry) => entry.entry_id === requested);
    return match === undefined
      ? { outcome: 'unauthorized', entryId: null }
      : { outcome: 'resolved', entryId: match.entry_id };
  }
  if (entries.length === 0) return { outcome: 'empty', entryId: null };
  if (entries.length === 1) return { outcome: 'resolved', entryId: entries[0].entry_id };
  return { outcome: 'required', entryId: null };
}

/** 解析阶段：`ready` 表示结论已落地（成功或显式失败面由 `outcome`/`errorCode` 区分）。 */
export type ChatBootstrapPhase = 'idle' | 'loading' | 'ready' | 'failed';

/** 会话结论：`new`（无 URL 会话 → 新对话空态）、`restored`（核属后恢复）、`unavailable`。 */
export type ChatConversationOutcome = 'new' | 'restored' | 'unavailable';

/** 页面级入口/会话解析状态（design §3.5）：字段名沿用服务端 wire 形状。 */
export interface ChatPageBootstrapSnapshot {
  entryPhase: ChatBootstrapPhase;
  entryOutcome: ChatEntryOutcome | null;
  entryErrorCode: string | null;
  /** 本次授权集合（入口选择由后续任务消费；页面只把它当服务端事实）。 */
  entries: WebchatEntry[];
  /** 解析落地后的入口；未落地为 null。 */
  entry: WebchatEntry | null;
  conversationPhase: ChatBootstrapPhase;
  conversationOutcome: ChatConversationOutcome | null;
  conversationErrorCode: string | null;
  conversationId: string | null;
  conversation: WebchatConversationDetail | null;
  /** 已应用的选择（解析成功与失败都记录），用于"同一选择不重复解析"的门控。 */
  appliedSelection: ChatRouteSelection | null;
}

/** 解析端口：只取 `WebchatClient` 的两个读方法（结构上没有任何写/认证能力）。 */
export interface ChatPageBootstrapClient {
  listEntries(options?: WebchatRequestOptions): Promise<WebchatEntryPage>;
  getConversation(
    conversationId: string,
    options?: WebchatRequestOptions
  ): Promise<WebchatConversationDetail>;
}

/** 身份作用域端口：`ChatAuthenticationService` 与 `useChatAuth` 控制器都满足（同一语义）。 */
export interface ChatIdentityScopePort {
  registerIdentityCleanup(cleanup: ChatIdentityCleanup): () => void;
  identitySignal(): AbortSignal;
}

export interface ChatPageBootstrapDeps {
  client: ChatPageBootstrapClient;
  identity: ChatIdentityScopePort;
}

export interface ChatPageBootstrap {
  snapshot(): ChatPageBootstrapSnapshot;
  subscribe(listener: (snapshot: ChatPageBootstrapSnapshot) => void): () => void;
  /** 按 URL 选择解析入口与会话（只读请求）；同一选择在飞时合并为一次。 */
  resolve(
    selection: ChatRouteSelection,
    options?: WebchatRequestOptions
  ): Promise<ChatPageBootstrapSnapshot>;
  /** 失败后的独立重试：重发当前选择，不交换 Token、不重发消息。 */
  retry(options?: WebchatRequestOptions): Promise<ChatPageBootstrapSnapshot>;
  /** 身份边界清场：回到未解析态并 fence 边界之后完成的迟到响应。 */
  reset(): void;
}

type ChatPageBootstrapListener = (snapshot: ChatPageBootstrapSnapshot) => void;

interface BootstrapCore {
  entryPhase: ChatBootstrapPhase;
  entryOutcome: ChatEntryOutcome | null;
  entryErrorCode: string | null;
  entries: WebchatEntry[];
  entry: WebchatEntry | null;
  conversationPhase: ChatBootstrapPhase;
  conversationOutcome: ChatConversationOutcome | null;
  conversationErrorCode: string | null;
  conversationId: string | null;
  conversation: WebchatConversationDetail | null;
  appliedSelection: ChatRouteSelection | null;
  /** 身份边界与每次解析各自递增；边界之后完成的旧解析据此被 fence。 */
  epoch: number;
  inFlight: Promise<ChatPageBootstrapSnapshot> | null;
}

interface BootstrapRuntime {
  client: ChatPageBootstrapClient;
  identity: ChatIdentityScopePort;
  core: BootstrapCore;
  listeners: Set<ChatPageBootstrapListener>;
  cached: ChatPageBootstrapSnapshot | null;
}

function initialCore(): BootstrapCore {
  return {
    entryPhase: 'idle',
    entryOutcome: null,
    entryErrorCode: null,
    entries: [],
    entry: null,
    conversationPhase: 'idle',
    conversationOutcome: null,
    conversationErrorCode: null,
    conversationId: null,
    conversation: null,
    appliedSelection: null,
    epoch: 0,
    inFlight: null
  };
}

/** 快照按引用缓存：`useSyncExternalStore` 要求同一状态返回同一对象。 */
function currentSnapshot(runtime: BootstrapRuntime): ChatPageBootstrapSnapshot {
  if (runtime.cached !== null) return runtime.cached;
  const { core } = runtime;
  runtime.cached = {
    entryPhase: core.entryPhase,
    entryOutcome: core.entryOutcome,
    entryErrorCode: core.entryErrorCode,
    entries: core.entries,
    entry: core.entry,
    conversationPhase: core.conversationPhase,
    conversationOutcome: core.conversationOutcome,
    conversationErrorCode: core.conversationErrorCode,
    conversationId: core.conversationId,
    conversation: core.conversation,
    appliedSelection: core.appliedSelection
  };
  return runtime.cached;
}

function emit(runtime: BootstrapRuntime): void {
  runtime.cached = null;
  const snapshot = currentSnapshot(runtime);
  for (const listener of [...runtime.listeners]) listener(snapshot);
}

function sameSelection(
  applied: ChatRouteSelection | null,
  requested: ChatRouteSelection
): boolean {
  if (applied === null) return false;
  return (
    applied.entryId === requested.entryId &&
    applied.conversationParam === requested.conversationParam &&
    applied.conversationId === requested.conversationId
  );
}

function entryOf(items: readonly WebchatEntry[], entryId: string | null): WebchatEntry | null {
  if (entryId === null) return null;
  const match = items.find((item) => item.entry_id === entryId);
  return match === undefined ? null : match;
}

function clearConversation(core: BootstrapCore): void {
  core.conversationPhase = 'idle';
  core.conversationOutcome = null;
  core.conversationErrorCode = null;
  core.conversationId = null;
  core.conversation = null;
}

/** 入口加载失败：显式失败态（不回落默认、不伪造空授权）；边界之后完成的失败被 fence。 */
function applyEntryFailure(
  runtime: BootstrapRuntime,
  epoch: number,
  code: string
): ChatPageBootstrapSnapshot {
  if (epoch !== runtime.core.epoch) return currentSnapshot(runtime);
  const { core } = runtime;
  core.entryPhase = 'failed';
  core.entryOutcome = null;
  core.entryErrorCode = code;
  core.entries = [];
  core.entry = null;
  clearConversation(core);
  emit(runtime);
  return currentSnapshot(runtime);
}

/** 落地入口结论：未授权/需要选择/无入口都停在入口阶段，不发会话请求。 */
function applyEntryResolution(
  runtime: BootstrapRuntime,
  epoch: number,
  resolution: ChatEntryResolution,
  items: readonly WebchatEntry[]
): ChatPageBootstrapSnapshot {
  if (epoch !== runtime.core.epoch) return currentSnapshot(runtime);
  const { core } = runtime;
  core.entryPhase = 'ready';
  core.entryOutcome = resolution.outcome;
  core.entryErrorCode = resolution.outcome === 'unauthorized' ? ENTRY_UNAUTHORIZED : null;
  core.entries = [...items];
  core.entry = entryOf(items, resolution.entryId);
  clearConversation(core);
  emit(runtime);
  return currentSnapshot(runtime);
}

/** 无 URL 会话 → 新对话空态：不发会话详情请求（`conversationId` 保持 null）。 */
function applyNewConversation(
  runtime: BootstrapRuntime,
  epoch: number
): ChatPageBootstrapSnapshot {
  if (epoch !== runtime.core.epoch) return currentSnapshot(runtime);
  const { core } = runtime;
  core.conversationPhase = 'ready';
  core.conversationOutcome = 'new';
  core.conversationErrorCode = null;
  core.conversationId = null;
  core.conversation = null;
  emit(runtime);
  return currentSnapshot(runtime);
}

/** 会话失败面：404/越权/非法标识都是显式不可用，不留下半份会话事实。 */
function applyConversationFailure(
  runtime: BootstrapRuntime,
  epoch: number,
  code: string
): ChatPageBootstrapSnapshot {
  if (epoch !== runtime.core.epoch) return currentSnapshot(runtime);
  const { core } = runtime;
  core.conversationPhase = 'failed';
  core.conversationOutcome = 'unavailable';
  core.conversationErrorCode = code;
  core.conversationId = null;
  core.conversation = null;
  emit(runtime);
  return currentSnapshot(runtime);
}

/**
 * 会话核属成功：`entry_id` 只是创建来源，跨入口共享时与当前 URL 入口不同是合法事实；
 * 用户+Agent 的访问边界由服务端 API-15 核验，页面不按来源入口拒绝会话。
 */
function applyConversation(
  runtime: BootstrapRuntime,
  epoch: number,
  detail: WebchatConversationDetail
): ChatPageBootstrapSnapshot {
  if (epoch !== runtime.core.epoch) return currentSnapshot(runtime);
  const { core } = runtime;
  core.conversationPhase = 'ready';
  core.conversationOutcome = 'restored';
  core.conversationErrorCode = null;
  core.conversationId = detail.conversation_id;
  core.conversation = detail;
  emit(runtime);
  return currentSnapshot(runtime);
}

/** 会话阶段：非法标识不发请求；无标识 → 新对话；有标识 → API-15 核属。 */
function resolveConversation(
  runtime: BootstrapRuntime,
  epoch: number,
  selection: ChatRouteSelection,
  options: WebchatRequestOptions
): Promise<ChatPageBootstrapSnapshot> {
  if (selection.conversationParam !== null && selection.conversationId === null) {
    return Promise.resolve(applyConversationFailure(runtime, epoch, CONVERSATION_ID_INVALID));
  }
  const conversationId = selection.conversationId;
  if (conversationId === null) return Promise.resolve(applyNewConversation(runtime, epoch));
  if (epoch === runtime.core.epoch) {
    runtime.core.conversationPhase = 'loading';
    emit(runtime);
  }
  return runtime.client.getConversation(conversationId, options).then(
    (detail) => applyConversation(runtime, epoch, detail),
    (error: unknown) => applyConversationFailure(runtime, epoch, webchatErrorCode(error))
  );
}

/** 入口核验 → 会话核属：入口未落地时不越过授权边界去请求会话。 */
function applyEntryPage(
  runtime: BootstrapRuntime,
  epoch: number,
  selection: ChatRouteSelection,
  page: WebchatEntryPage,
  options: WebchatRequestOptions
): Promise<ChatPageBootstrapSnapshot> {
  const resolution = resolveChatEntry(selection, page.items);
  if (resolution.outcome !== 'resolved' || resolution.entryId === null) {
    return Promise.resolve(applyEntryResolution(runtime, epoch, resolution, page.items));
  }
  applyEntryResolution(runtime, epoch, resolution, page.items);
  return resolveConversation(runtime, epoch, selection, options);
}

/** 发起一次解析：入口请求挂在当前身份信号上（身份边界即中止），旧解析按 epoch fence。 */
function startResolution(
  runtime: BootstrapRuntime,
  selection: ChatRouteSelection,
  options: WebchatRequestOptions
): Promise<ChatPageBootstrapSnapshot> {
  const { core } = runtime;
  core.epoch += 1;
  const epoch = core.epoch;
  core.appliedSelection = selection;
  core.entryPhase = 'loading';
  core.entryOutcome = null;
  core.entryErrorCode = null;
  clearConversation(core);
  emit(runtime);
  const signal = options.signal ?? runtime.identity.identitySignal();
  return runtime.client
    .listEntries({ signal })
    .then(
      (page) => applyEntryPage(runtime, epoch, selection, page, { signal }),
      (error: unknown) => applyEntryFailure(runtime, epoch, webchatErrorCode(error))
    );
}

/** 身份边界清场：清空入口/会话解析并递增 epoch（迟到响应不再写状态）。 */
function resetResolution(runtime: BootstrapRuntime): void {
  const { core } = runtime;
  core.epoch += 1;
  core.inFlight = null;
  core.appliedSelection = null;
  core.entryPhase = 'idle';
  core.entryOutcome = null;
  core.entryErrorCode = null;
  core.entries = [];
  core.entry = null;
  clearConversation(core);
  emit(runtime);
}

/** 构造页面级入口/会话解析控制器；一个页面一个实例（React 绑定见 `ChatPage` 组件）。 */
export function createChatPageBootstrap(deps: ChatPageBootstrapDeps): ChatPageBootstrap {
  const runtime: BootstrapRuntime = {
    client: deps.client,
    identity: deps.identity,
    core: initialCore(),
    listeners: new Set(),
    cached: null
  };
  // 控制器自带身份边界登记：退出/到期/撤销/冲突/切主体都会清空解析并 fence 迟到响应。
  // 控制器与身份状态机同属页面作用域（同时创建、同时随页面销毁），所以登记无需单独注销。
  deps.identity.registerIdentityCleanup(() => {
    resetResolution(runtime);
  });
  const resolve = (
    selection: ChatRouteSelection,
    options: WebchatRequestOptions = {}
  ): Promise<ChatPageBootstrapSnapshot> => {
    if (runtime.core.inFlight !== null && sameSelection(runtime.core.appliedSelection, selection)) {
      return runtime.core.inFlight;
    }
    const action = startResolution(runtime, selection, options);
    const settled = action.finally(() => {
      if (runtime.core.inFlight === settled) runtime.core.inFlight = null;
    });
    runtime.core.inFlight = settled;
    return settled;
  };
  return {
    snapshot: () => currentSnapshot(runtime),
    subscribe(listener) {
      runtime.listeners.add(listener);
      return () => {
        runtime.listeners.delete(listener);
      };
    },
    resolve,
    retry(options = {}) {
      const selection = runtime.core.appliedSelection;
      if (selection === null) return Promise.resolve(currentSnapshot(runtime));
      return resolve(selection, options);
    },
    reset() {
      resetResolution(runtime);
    }
  };
}

/** 页面视图：认证 → 配置 → 入口 → 会话逐级收敛，每一级都有自己的 loading/失败面。 */
export type ChatPageView =
  | { kind: 'token-access'; submitting: boolean; errorCode: string | null }
  | { kind: 'config-loading' }
  | { kind: 'config-failed'; errorCode: string | null }
  | { kind: 'entry-loading' }
  | { kind: 'entry-failed'; errorCode: string | null }
  | { kind: 'entry-empty' }
  | { kind: 'entry-required' }
  | { kind: 'entry-unauthorized' }
  | { kind: 'conversation-loading'; entry: WebchatEntry }
  | { kind: 'conversation-unavailable'; entry: WebchatEntry; errorCode: string | null }
  | {
      kind: 'workspace';
      entry: WebchatEntry;
      conversationId: string | null;
      conversation: WebchatConversationDetail | null;
    };

export interface ChatPageViewInput {
  auth: ChatAuthenticationSnapshot;
  config: ClientConfigSnapshot;
  bootstrap: ChatPageBootstrapSnapshot;
}

/** 由三个快照推导视图：错误面先于下一级加载态，未认证不暴露任何私有状态。 */
export function chatPageView(input: ChatPageViewInput): ChatPageView {
  const { auth, config, bootstrap } = input;
  if (auth.state !== 'authenticated') {
    return {
      kind: 'token-access',
      submitting: auth.state === 'exchanging',
      errorCode: auth.errorCode
    };
  }
  if (config.loadState !== 'ready') {
    return config.loadState === 'failed'
      ? { kind: 'config-failed', errorCode: config.errorCode }
      : { kind: 'config-loading' };
  }
  if (bootstrap.entryPhase === 'failed') {
    return { kind: 'entry-failed', errorCode: bootstrap.entryErrorCode };
  }
  if (bootstrap.entryPhase !== 'ready') return { kind: 'entry-loading' };
  if (bootstrap.entryOutcome === 'empty') return { kind: 'entry-empty' };
  if (bootstrap.entryOutcome === 'required') return { kind: 'entry-required' };
  if (bootstrap.entryOutcome === 'unauthorized') return { kind: 'entry-unauthorized' };
  const entry = bootstrap.entry;
  if (entry === null) {
    // 不可达分支：`resolved` 必然带入口；保持加载态而不是伪造工作区。
    return { kind: 'entry-loading' };
  }
  if (bootstrap.conversationPhase === 'failed') {
    return {
      kind: 'conversation-unavailable',
      entry,
      errorCode: bootstrap.conversationErrorCode
    };
  }
  if (bootstrap.conversationPhase !== 'ready') {
    return { kind: 'conversation-loading', entry };
  }
  return {
    kind: 'workspace',
    entry,
    conversationId: bootstrap.conversationId,
    conversation: bootstrap.conversation
  };
}

export interface ChatPageResolutionGateInput {
  auth: ChatAuthenticationSnapshot;
  config: ClientConfigSnapshot;
  bootstrap: ChatPageBootstrapSnapshot;
  selection: ChatRouteSelection;
}

/**
 * 是否该发起（或重发）解析：认证 + 配置就绪，且当前 URL 选择还没有被应用。
 *
 * 失败也会记录 `appliedSelection`，所以这里不会自动重试（由用户点重试触发）；配置 reload
 * 不改变已应用选择，因此不会移动会话或重新提交任何东西。
 */
export function chatPageResolutionNeeded(input: ChatPageResolutionGateInput): boolean {
  const { auth, config, bootstrap, selection } = input;
  if (auth.state !== 'authenticated') return false;
  if (config.loadState !== 'ready') return false;
  if (bootstrap.entryPhase === 'loading') return false;
  return !sameSelection(bootstrap.appliedSelection, selection);
}

/** 会话失败面的本地化词条：键名与稳定码同名（RULE-i18n-001）。 */
const CONVERSATION_ERROR_KEYS: Record<string, string> = {
  COMMON_NOT_FOUND: 'chat.page.conversationUnavailable',
  CONVERSATION_ID_INVALID: 'chat.page.conversationInvalid',
  CONVERSATION_EXPIRED: 'chat.page.conversationExpired'
};

export const CONVERSATION_ERROR_FALLBACK_KEY = 'chat.page.conversationFailed';

/** 会话不可用的提示词条：只吃稳定码，未知码与本地码落同名/兜底词条，失败绝不静默。 */
export function conversationErrorKey(errorCode: string | null): string {
  if (errorCode === null) return CONVERSATION_ERROR_FALLBACK_KEY;
  return CONVERSATION_ERROR_KEYS[errorCode] ?? CONVERSATION_ERROR_FALLBACK_KEY;
}

/**
 * 页面级动作失败的提示词条：失效附件与未登记码各有明确文案，其余稳定码交给输入区同一映射。
 *
 * 失败只经稳定码传播（不携带原始内部内容），所以这里也不会回显任何服务端正文。
 */
export function chatActionFailureKey(code: string | null): string {
  if (code === ATTACHMENT_UNAVAILABLE) return 'chat.thread.attachmentUnavailable';
  if (code === null) return 'chat.thread.localFailed';
  return pendingSendErrorKey(code);
}

/** 用户主动清空 Token 输入：页面不持有本地提示（唯一来源是认证快照），无需额外清理。 */
const NOOP = (): void => {};

/**
 * 即发即忘：控制器已把失败落到自己的快照/失败端口（页面显式展示），这里只兜住 rejection，
 * 不产生未处理拒绝，也不吞掉任何未上报的失败。
 */
function fireAndForget(action: Promise<unknown>): void {
  action.catch(() => undefined);
}

/** 停止状态机的 React 绑定（与 TASK-082 `useRunEvents` 同构）：身份清场 + 可见 Run 绑定 + 卸载释放。 */
export interface RunStopBinding {
  snapshot: RunStopState;
  controller: RunStopController;
}

function useRunStopBinding(
  client: WebchatClient,
  auth: ChatAuthController,
  visibleRunId: string | null
): RunStopBinding {
  const service = useMemo(() => createRunStopController(client), [client]);
  const snapshot = useSyncExternalStore(service.subscribe, service.snapshot, service.snapshot);
  const registerIdentityCleanup = auth.registerIdentityCleanup;

  useEffect(() => {
    const unregister = registerIdentityCleanup(() => {
      service.reset();
    });
    return () => {
      unregister();
    };
  }, [registerIdentityCleanup, service]);

  useEffect(() => {
    service.setVisibleRun(visibleRunId);
  }, [service, visibleRunId]);

  useEffect(
    () => () => {
      service.dispose();
    },
    [service]
  );

  return { snapshot, controller: service };
}

/** 确认状态机的 React 绑定：同一份身份清场/卸载释放语义（提交单飞由状态机持有）。 */
export interface ConfirmationBinding {
  snapshot: ConfirmationState;
  controller: ConfirmationController;
}

function useConfirmationBinding(client: WebchatClient, auth: ChatAuthController): ConfirmationBinding {
  const service = useMemo(() => createConfirmationController({ port: client }), [client]);
  const snapshot = useSyncExternalStore(service.subscribe, service.snapshot, service.snapshot);
  const registerIdentityCleanup = auth.registerIdentityCleanup;

  useEffect(() => {
    const unregister = registerIdentityCleanup(() => {
      service.reset();
    });
    return () => {
      unregister();
    };
  }, [registerIdentityCleanup, service]);

  useEffect(
    () => () => {
      service.dispose();
    },
    [service]
  );

  return { snapshot, controller: service };
}

/** 确认恢复的固定消息号：一个**题目**一个号，重试沿用原值；同一 Run 的下一题必须换号。 */
function useConfirmationMessageId(
  runId: string | null,
  confirmationId: string | null
): string | null {
  return useMemo(
    () => (runId === null || confirmationId === null ? null : newRequestId()),
    [runId, confirmationId]
  );
}

/**
 * Draft 确认绑定：typed 任务中心 client（`services/taskCenterApi`）只提供 `confirmDraft`，
 * 结构上没有 Run resume 能力；控制器在身份边界清空、卸载释放。
 *
 * 卡片状态按 `draft_id` 持有在页面工作区里：历史与当前流共用同一份状态，切 Tab 不丢。
 */
function useDraftConfirmationBinding(auth: ChatAuthController): {
  snapshot: DraftConfirmState;
  binding: DraftConfirmationBinding;
} {
  const taskCenter = useMemo(() => createTaskCenterClient(), []);
  const draftService = useMemo(
    () => createDraftConfirmController({ port: taskCenter }),
    [taskCenter]
  );
  const snapshot = useSyncExternalStore(draftService.subscribe, draftService.snapshot, draftService.snapshot);
  const registerIdentityCleanup = auth.registerIdentityCleanup;

  useEffect(() => {
    const unregister = registerIdentityCleanup(() => {
      draftService.reset();
    });
    return () => {
      unregister();
    };
  }, [registerIdentityCleanup, draftService]);

  useEffect(
    () => () => {
      draftService.dispose();
    },
    [draftService]
  );

  const binding = useMemo<DraftConfirmationBinding>(
    () => ({
      entry: draftService.entry,
      confirm: draftService.confirm,
      retry: draftService.retry
    }),
    [draftService]
  );
  return { snapshot, binding };
}

/**
 * 确认成功后刷新服务端真相：重读当前会话（历史里同一 Draft 卡片的持久事实 + Run 收敛）。
 * 不乐观伪造 Schedule 状态——页面只展示回执里的真实字段。
 */
function useDraftConfirmedRefresh(input: {
  conversationId: string | null;
  state: DraftConfirmState;
  conversations: ConversationsController;
}): void {
  const handled = useRef<Set<string>>(new Set());
  const { conversationId, state, conversations } = input;
  const select = conversations.select;
  useEffect(() => {
    if (conversationId === null) return;
    for (const [draftId, entry] of Object.entries(state.entries)) {
      if (entry.phase !== 'SUBMITTED' || entry.receipt === null) continue;
      const key = `${draftId}:${entry.receipt.schedule_id}`;
      if (handled.current.has(key)) continue;
      handled.current.add(key);
      fireAndForget(select(conversationId));
    }
  }, [conversationId, state, select]);
}

interface AcceptedRunInput {
  accepted: WebchatMessageAccepted | null;
  conversations: ConversationsController;
  runEvents: RunEventsController;
}

/**
 * 受理回执落地：重读权威详情/消息（用户气泡与活跃 Run 的唯一来源）后订阅该 Run（`watch` 是
 * TASK-082 的唯一订阅接缝，同目标幂等）。同一回执只处理一次；失败面由控制器快照显式展示。
 */
function useAcceptedRun(input: AcceptedRunInput): void {
  const { accepted, conversations, runEvents } = input;
  const handled = useRef<WebchatMessageAccepted | null>(null);
  const select = conversations.select;
  const refresh = conversations.refresh;
  const watch = runEvents.watch;

  useEffect(() => {
    if (accepted === null || handled.current === accepted) return;
    handled.current = accepted;
    const target = {
      conversationId: accepted.conversation_id,
      runId: accepted.run_id,
      submissionId: null,
      detailSeq: 0,
      status: accepted.status,
      executionStatus: accepted.execution_status,
      confirmation: null
    };
    // 先重读详情（同步中止旧视图信号），详情落地后再订阅受理的 Run：不先开一条马上被关的流。
    // 受理回执是服务端事实：索引（派生标题/最近活动/活跃状态）随之重读；详情读取成败不影响这一点。
    const settle = (): void => {
      fireAndForget(refresh());
      watch(target);
    };
    fireAndForget(select(accepted.conversation_id).then(settle, settle));
  }, [accepted, select, refresh, watch]);
}

interface ScopedDraftInput {
  conversationId: string | null;
  conversations: ConversationsController;
  pendingSend: PendingSendHookResult;
}

/**
 * 按会话草稿（design §3.5 `pendingSend`）：输入实时写 TASK-078 的有界多槽暂存（切回可续写），
 * 切会话时把该会话草稿喂回单槽输入；受理落地即清空该会话暂存（已发送的文本不复活）。
 */
function useScopedDraft(input: ScopedDraftInput): (value: string) => void {
  const { conversationId, conversations, pendingSend } = input;
  const scoped = useRef<string | null | undefined>(undefined);
  const accepted = pendingSend.snapshot.accepted;
  const setText = pendingSend.setText;
  const setDraft = conversations.setDraft;
  const draft = conversations.draft;

  useEffect(() => {
    if (scoped.current === conversationId) return;
    scoped.current = conversationId;
    const stored = conversationId === null ? '' : draft(conversationId);
    if (stored !== '') setText(stored);
  }, [conversationId, draft, setText]);

  useEffect(() => {
    if (accepted === null) return;
    setDraft(accepted.conversation_id, '');
  }, [accepted, setDraft]);

  return useCallback(
    (value: string) => {
      setText(value);
      if (conversationId !== null) setDraft(conversationId, value);
    },
    [conversationId, setDraft, setText]
  );
}

interface ConfirmationRefreshInput {
  conversationId: string | null;
  confirmationId: string | null;
  state: ConfirmationState;
  conversations: ConversationsController;
}

/** 确认提交成功：重读权威详情（Run 阶段/确认事实的唯一来源），同一回执只刷新一次。 */
function useConfirmationRefresh(input: ConfirmationRefreshInput): void {
  const { conversationId, confirmationId, state, conversations } = input;
  const receipt: WebchatResumeReceipt | null = state.phase === 'SUBMITTED' ? state.receipt : null;
  const finalFailure =
    state.phase === 'FAILED' && isConfirmationFailureFinal(state.errorCode)
      ? `failed:${confirmationId ?? ''}:${state.runId ?? ''}:${state.errorCode ?? ''}`
      : null;
  const refreshToken: WebchatResumeReceipt | string | null = receipt ?? finalFailure;
  const handled = useRef<WebchatResumeReceipt | string | null>(null);
  const select = conversations.select;

  useEffect(() => {
    if (refreshToken === null || handled.current === refreshToken || conversationId === null) return;
    handled.current = refreshToken;
    fireAndForget(select(conversationId));
  }, [refreshToken, conversationId, select]);
}

/**
 * 流式正文：把上游较大的 delta 块按固定节拍平滑吐字，并复用最终消息的 Markdown 渲染。
 *
 * Draft 卡片与正文/附件一样是本 Run 的发布事实：正文还没到也要立即展示（用户要确认的是
 * 配置，不是文字）。历史里已回放的同一 Draft 由调用方过滤，避免刷新后出现两张卡。
 */
function ChatStreamingReply(props: {
  streaming: StreamingReplyProps | null;
  drafts: readonly WebchatScheduleDraftReady[];
  draftConfirmation?: DraftConfirmationBinding;
  onDownloadAttachment(attachment: WebchatAttachment): void;
}) {
  const { t } = useTranslation();
  const streaming = props.streaming;
  const target = streaming?.text ?? '';
  const runId = streaming?.runId ?? '';
  const visible = useSmoothStreamingText(target, runId);
  // 附件/草稿可能在正文之前就发布：没有正文也要把卡片显示出来。
  if (
    streaming === null ||
    (target === '' && streaming.attachments.length === 0 && props.drafts.length === 0)
  ) {
    return null;
  }
  const clockSource = streaming.startedAt ?? streaming.queuedAt;
  const clock = messageClock(clockSource ?? undefined);
  const typing = visible.length < target.length;
  return (
    <div className="chat-message-item chat-message-item-assistant chat-message-item-streaming">
      <Avatar size="small" className="chat-message-avatar" aria-hidden="true">
        <IconCustomerSupport />
      </Avatar>
      <div className="chat-message-body">
        <div className="chat-message-meta">
          <span className="chat-message-role">{t(MESSAGE_ROLE_KEYS.ASSISTANT)}</span>
          {clock === null ? null : (
            <time className="chat-message-time" dateTime={clockSource ?? undefined}>
              {clock}
            </time>
          )}
        </div>
        <div
          data-testid="chat-streaming-reply"
          data-phase={streaming.phase}
          data-run-id={streaming.runId}
        >
          <MessageContent text={target === '' ? '' : visible} />
          {typing ? <span className="chat-message-cursor" aria-hidden="true" /> : null}
        </div>
        {streaming.attachments.length === 0 ? null : (
          <div className="chat-message-attachments">
            {streaming.attachments.map((attachment) => (
              <MessageAttachmentCard
                key={`${attachment.artifact_id}:${attachment.checksum}`}
                attachment={attachment}
                onDownload={props.onDownloadAttachment}
              />
            ))}
          </div>
        )}
        {props.drafts.map((draft) => (
          <DraftCard
            key={draft.draft_id}
            draft={draft}
            entry={props.draftConfirmation?.entry(draft.draft_id) ?? IDLE_DRAFT_CONFIRM}
            nowMs={Date.now()}
            onConfirm={(target) => props.draftConfirmation?.confirm(target)}
            onRetry={(draftId) => props.draftConfirmation?.retry(draftId)}
          />
        ))}
      </div>
    </div>
  );
}

/** 新对话状态：输入前明示当前作用域（首条消息创建会话，标题由服务端首条消息落定）。 */
function ChatNewConversationNotice() {
  const { t } = useTranslation();
  return (
    <div className="chat-page-notice" data-testid="chat-new-conversation">
      <Typography.Text type="secondary">{t('chat.page.newConversation')}</Typography.Text>
    </div>
  );
}

interface ChatRunActionsProps {
  run: ActiveRunState | null;
  connection: RunConnectionSnapshot;
  runEvents: RunEventsController;
}

/** 运行操作面：可见 Run 的持久状态 + 停止状态机 + 恢复动作；无可见 Run 不渲染空占位。 */
function ChatRunActions(props: ChatRunActionsProps) {
  const run = props.run;
  if (run === null) return null;
  return (
    <RunActions
      status={run.status}
      executionStatus={run.executionStatus}
      tool={run.tool}
      connection={props.connection}
      onRetry={() => props.runEvents.retry()}
      onRecover={() => props.runEvents.recover()}
    />
  );
}

interface ChatConfirmationProps {
  run: ActiveRunState | null;
  messageId: string | null;
  binding: ConfirmationBinding;
}

/** 原 Run 确认卡：完整候选 + 服务端 submission/source 原样带出；无待确认不占位。
 *
 * 多选勾选与自定义输入的状态由本层持有（卡片是无状态展示单元），Run 切换时清空（不把 A 的选择
 * 带进 B）。
 */
function ChatConfirmation(props: ChatConfirmationProps) {
  const run = props.run;
  const projection = run === null ? null : run.confirmation;
  const messageId = props.messageId;
  const runId = run === null ? null : run.runId;
  const [selectedValues, setSelectedValues] = useState<readonly string[]>([]);
  const [customText, setCustomText] = useState('');
  const confirmationId = projection?.submission_id ?? null;
  const now = useRunClock(run !== null);
  useEffect(() => {
    setSelectedValues([]);
    setCustomText('');
  }, [runId, confirmationId]);
  if (run === null || projection === null || messageId === null) return null;
  const controller = props.binding.controller;
  return (
    <ConfirmationCard
      runId={run.runId}
      confirmation={projection}
      messageId={messageId}
      submitting={props.binding.snapshot.phase === 'SUBMITTING'}
      errorCode={props.binding.snapshot.errorCode}
      nowMs={now}
      selectedValues={selectedValues}
      customText={customText}
      onToggleOption={(value) =>
        setSelectedValues((cur) =>
          cur.includes(value) ? cur.filter((v) => v !== value) : [...cur, value]
        )
      }
      onCustomChange={setCustomText}
      onConfirm={(input) => controller.confirm(run.runId, projection, input)}
    />
  );
}

interface ChatMessageAreaProps {
  conversationId: string | null;
  loading: boolean;
  messages: MessagesController;
  run: ActiveRunState | null;
  streaming: StreamingReplyProps | null;
  connection: RunConnectionSnapshot;
  confirmation: ConfirmationBinding;
  confirmationMessageId: string | null;
  draftConfirmation: DraftConfirmationBinding;
  runEvents: RunEventsController;
  onRetryHistory(): void;
  onDownloadAttachment(attachment: WebchatAttachment): void;
}

/** 消息区装配：新对话提示 + 消息线程 + 流式正文 + 运行面 + 确认卡（同一滚动视口）。 */
function ChatMessageArea(props: ChatMessageAreaProps) {
  const { t } = useTranslation();
  const history = props.messages.history;
  const hasMessages = history.items.length > 0;
  const run = props.run;
  // 历史已回放的 Draft 只渲染一次：流式卡片按 draft_id 去重（刷新后历史与流表示同一事实）。
  const historyDraftIds = new Set<string>();
  for (const message of history.items) {
    if (message.draft !== null && message.draft !== undefined) {
      historyDraftIds.add(message.draft.draft_id);
    }
  }
  const liveDrafts = (props.streaming?.drafts ?? []).filter(
    (draft) => !historyDraftIds.has(draft.draft_id)
  );
  const thinkingAnchor =
    run === null
      ? undefined
      : thinkingAnchorOf({
          runStatus: run.status,
          executionStatus: run.executionStatus,
          hasVisibleContent:
            props.streaming !== null &&
            (props.streaming.text !== '' || props.streaming.attachments.length > 0)
        });
  return (
    <div className="chat-message-column">
      {props.conversationId === null ? <ChatNewConversationNotice /> : null}
      <MessageThread
        messages={history.items}
        loading={props.loading && !hasMessages}
        loadingOlder={history.loadingOlder}
        hasOlder={history.hasOlder}
        errorCode={history.errorCode}
        failureCode={props.messages.failureCode}
        onLoadOlder={props.messages.loadOlder}
        onRetry={props.onRetryHistory}
        onDownloadAttachment={props.onDownloadAttachment}
        draftConfirmation={props.draftConfirmation}
      />
      {thinkingAnchor === undefined ? null : <ChatThinking />}
      <ChatStreamingReply
        streaming={withoutPersistedReply(props.streaming, history.items)}
        drafts={liveDrafts}
        draftConfirmation={props.draftConfirmation}
        onDownloadAttachment={props.onDownloadAttachment}
      />
      <ChatRunActions
        run={props.run}
        connection={props.connection}
        runEvents={props.runEvents}
      />
      <ChatConfirmation
        run={props.run}
        messageId={props.confirmationMessageId}
        binding={props.confirmation}
      />
    </div>
  );
}

/** 工作区装配端口：页面持有的控制器（一个页面一个实例，展示组件只收 typed props 与事件）。 */
export interface ChatWorkspacePorts {
  client: WebchatClient;
  auth: ChatAuthController;
  config: ClientConfigController;
  conversations: ConversationsController;
  notifications: NotificationsController;
  runEvents: RunEventsController;
  pendingSend: PendingSendHookResult;
}

export interface ChatWorkspaceProps extends ChatWorkspacePorts {
  entry: WebchatEntry;
  /** URL 已核属的会话：视图尚未落地时仍按加载态展示，不显示空态假象。 */
  expectedConversationId: string | null;
  /** 删除成功后的收尾（页面层清 URL 参数；worktree 组合本身不依赖 Router）。 */
  onConversationDeleted?(conversationId: string): void;
  onActionFailure(error: unknown): void;
}

/** 输入区装配：阶段/输入/附件/错误面全部来自 TASK-081 快照，限额只来自 API-19 投影。 */
function ChatComposerSurface(props: {
  disabled: boolean;
  loading: boolean;
  policy: ComposerAttachmentPolicy | null;
  pendingSend: PendingSendHookResult;
  run: ActiveRunState | null;
  stop: RunStopBinding;
  onTextChange(value: string): void;
  onSend(): void;
}) {
  const { t } = useTranslation();
  const pendingSend = props.pendingSend;
  const run = props.run;
  const runActive = run !== null && !isTerminalRunStatus(run.status);
  const now = useRunClock(runActive);
  const confirmation = run?.confirmation ?? null;
  const cardPending =
    runActive &&
    confirmation !== null &&
    !confirmationExpired(confirmation.expires_at, now);
  // 只有已失效的卡片（或详情已隐藏卡片）时恢复普通输入：发送/上传重新可用，
  // 主操作回到发送。RUNNING 等其它活跃态仍只保留停止。
  const cardExpiredOnly =
    runActive && run?.status === 'WAITING_INPUT' && !cardPending;
  const stopPrimary = runActive && !cardExpiredOnly;
  const stopView = run === null ? null : runStopView(run.status, props.stop.snapshot);
  const stopDisabled =
    stopView !== null &&
    (stopView.kind === 'confirming' ||
      stopView.kind === 'stopping' ||
      stopView.kind === 'stopped' ||
      stopView.kind === 'unavailable');
  const handleStop = (): void => {
    if (run === null || stopView === null) return;
    if (stopView.kind === 'unknown' || stopView.kind === 'failed') {
      props.stop.controller.retryStop();
      return;
    }
    if (stopView.kind === 'idle') props.stop.controller.requestStop(run.runId);
  };
  const stopNotice =
    runActive && stopView !== null && stopView.kind !== 'idle' ? (
      <RunStopRegion
        view={stopView}
        showAction={false}
        onRequestStop={() => props.stop.controller.requestStop(run?.runId ?? '')}
        onConfirmStop={() => props.stop.controller.confirmStop()}
        onDismissStop={() => props.stop.controller.dismissStop()}
        onRetryStop={() => props.stop.controller.retryStop()}
      />
    ) : null;
  return (
    <>
      {props.loading ? (
        <div className="chat-composer-loading" data-testid="chat-message-loading-inline">
          <Spin size="small" />
          <Typography.Text type="secondary">
            {t('chat.workspace.loadingSelection')}
          </Typography.Text>
        </div>
      ) : null}
      <ChatComposer
        disabled={props.disabled}
        phase={pendingSend.snapshot.phase}
        text={pendingSend.snapshot.text}
        onTextChange={props.onTextChange}
        attachments={pendingSend.snapshot.attachments}
        attachmentPolicy={props.policy}
        expiredUploadIds={pendingSend.snapshot.expiredUploadIds}
        inputErrorCode={pendingSend.snapshot.inputErrorCode}
        errorCode={pendingSend.snapshot.errorCode}
        outcomeUnknown={pendingSend.snapshot.outcomeUnknown}
        inputFrozen={pendingSend.snapshot.inputFrozen}
        onAddFiles={pendingSend.addFiles}
        onRemoveAttachment={pendingSend.removeAttachment}
        onSend={props.onSend}
        onRetry={() => {
          fireAndForget(pendingSend.retry());
        }}
        onDiscard={pendingSend.discard}
        onCancel={pendingSend.cancel}
        runActive={stopPrimary}
        cardPending={cardPending}
        stopDisabled={stopDisabled}
        stopNotice={stopNotice}
        onStop={handleStop}
      />
    </>
  );
}

interface ChatWorkspaceActionsInput {
  conversationId: string | null;
  client: WebchatClient;
  conversations: ConversationsController;
  pendingSend: PendingSendHookResult;
  onActionFailure(error: unknown): void;
}

interface ChatWorkspaceActions {
  retryHistory(): void;
  sendNow(): void;
  downloadAttachment(attachment: WebchatAttachment): void;
}

/**
 * 工作区动作（全部即发即忘：失败已由控制器快照/失败端口显式上报）：
 * 线程重试重读权威页、无会话时先建会话再发送、附件取件走授权下载面。
 */
function useChatWorkspaceActions(input: ChatWorkspaceActionsInput): ChatWorkspaceActions {
  const { conversationId, client, conversations, pendingSend, onActionFailure } = input;
  const select = conversations.select;
  const create = conversations.create;
  const downloadAttachment = useMemo(
    () =>
      createAttachmentDownloader(client, onActionFailure, {
        conversationId: conversationId ?? ''
      }),
    [client, onActionFailure, conversationId]
  );
  const retryHistory = useCallback((): void => {
    if (conversationId === null) return;
    fireAndForget(select(conversationId));
  }, [conversationId, select]);
  const sendNow = useCallback((): void => {
    if (conversationId !== null) {
      fireAndForget(pendingSend.send());
      return;
    }
    const text = pendingSend.snapshot.text;
    fireAndForget(
      create().then((result) => {
        if (!result.created) return; // 失败面由控制器 `index.errorCode` 显式展示
        pendingSend.setText(text);
        return pendingSend.send();
      })
    );
  }, [conversationId, create, pendingSend]);
  return { retryHistory, sendNow, downloadAttachment };
}

/** 工作区状态：真实控制器快照 + 已绑定的动作（本组件不复制状态）。 */
interface ChatWorkspaceState {
  selection: ConversationSelectionSnapshot;
  conversationId: string | null;
  messages: MessagesController;
  run: ActiveRunState | null;
  streaming: StreamingReplyProps | null;
  connection: RunConnectionSnapshot;
  stop: RunStopBinding;
  confirmation: ConfirmationBinding;
  confirmationMessageId: string | null;
  draftConfirmation: DraftConfirmationBinding;
  changeDraft(value: string): void;
  actions: ChatWorkspaceActions;
}

/**
 * 工作区状态装配：控制器由页面持有，本 hook 只做接线与事件绑定（不复制任何状态）。
 * 会话状态（TASK-078）、消息页（TASK-080）、输入/发送（TASK-081）、回复订阅（TASK-082）、
 * 停止/确认状态机（TASK-083）、通知（TASK-084）都在这里接进同一编排接缝；身份边界与卸载
 * 释放由各控制器自己的登记/释放语义承担（`registerIdentityCleanup` + `dispose`）。
 */
function useChatWorkspaceState(props: ChatWorkspaceProps): ChatWorkspaceState {
  const { client, auth, conversations, notifications, runEvents, pendingSend, onActionFailure } = props;
  const selection = conversations.snapshot.selection;
  const conversationId = selection.conversationId;
  const messages = useMessages(conversations, conversationId, selection.generation);
  const run = runEvents.run;
  const stop = useRunStopBinding(client, auth, run === null ? null : run.runId);
  const confirmation = useConfirmationBinding(client, auth);
  const confirmationId = run?.confirmation?.submission_id ?? null;
  const confirmationMessageId = useConfirmationMessageId(
    run === null ? null : run.runId,
    confirmationId
  );
  useEffect(() => {
    // 同一 Run 的下一题是新的提交身份：上一题的终态失败/回执不能锁住新卡。
    confirmation.controller.reset();
  }, [confirmationId, confirmation.controller]);
  const draft = useDraftConfirmationBinding(auth);
  const changeDraft = useScopedDraft({ conversationId, conversations, pendingSend });
  const actions = useChatWorkspaceActions({
    conversationId,
    client,
    conversations,
    pendingSend,
    onActionFailure
  });

  useAcceptedRun({ accepted: pendingSend.snapshot.accepted, conversations, runEvents });
  useConfirmationRefresh({
    conversationId,
    confirmationId,
    state: confirmation.snapshot,
    conversations
  });
  useDraftConfirmedRefresh({
    conversationId,
    state: draft.snapshot,
    conversations
  });

  return {
    selection,
    conversationId,
    messages,
    run,
    streaming: runEvents.streaming,
    connection: runEvents.connection,
    stop,
    confirmation,
    confirmationMessageId,
    draftConfirmation: draft.binding,
    changeDraft,
    actions
  };
}

/**
 * 活跃会话自动已读：选中且页面可见时，把该会话的未读整体标读；隐藏页/别的会话保留未读。
 * 这样“我在对话窗口里”不再被通知打扰，侧栏只对真正没看的会话显示标记。
 */
function useActiveConversationRead(
  notifications: NotificationsController,
  conversationId: string | null
): void {
  const unread =
    conversationId === null
      ? 0
      : notifications.snapshot.unreadByConversation[conversationId];
  useEffect(() => {
    if (conversationId === null || unread === undefined || unread <= 0) return;
    const mark = (): void => {
      if (document.visibilityState === 'visible') {
        notifications.markConversationRead(conversationId);
      }
    };
    mark();
    document.addEventListener('visibilitychange', mark);
    return () => document.removeEventListener('visibilitychange', mark);
  }, [conversationId, unread, notifications]);
}

/**
 * 终态刷新：Run 结束后重读会话详情/历史，把最终 assistant 消息落到线程，再把流式缓存收敛掉。
 * 没有这一步，流式正文结束后最终消息既不在历史、又被流式层清掉，表现为“回复消失/不流式”。
 */
function useTerminalRunRefresh(
  conversationId: string | null,
  run: ActiveRunState | null,
  conversations: ConversationsController
): void {
  const { t } = useTranslation();
  const refreshed = useRef<string | null>(null);
  const select = conversations.select;
  useEffect(() => {
    if (conversationId === null || run === null) return;
    if (runActivityPhase(run.status, run.executionStatus) !== 'terminal') return;
    // 取消没有最终 assistant 消息；刷新会把运行面移除，用户看不到「已停止」。保留停止态，
    // 由 RunActions 继续展示；完成/失败才需要重读历史收敛最终正文。
    if (run.status === 'CANCELLED') return;
    if (refreshed.current === run.runId) return;
    refreshed.current = run.runId;
    // 失败已落结论消息时不再弹通用提示（否则和结论正文自相矛盾，还让用户重发）。
    if (run.status === 'FAILED' && !run.hasReply) Tips.error(t('chat.run.failure'));
    fireAndForget(select(conversationId));
    // Run 状态在控制器内原地更新：依赖必须取标量字段，不能只依赖 run 引用。
  }, [conversationId, run?.runId, run?.status, run?.executionStatus?.stage, select, t]);
}

/**
 * 流式/新消息跟随底部：用户停在底部时随增量滚动；主动上翻后不抢滚动位置。
 * 这是“流式回复看不见”的关键——只在顶部看，增量会一直在视口下面。
 */
function useStickToBottom(
  viewportRef: RefObject<HTMLDivElement>,
  streamingText: string,
  messageCount: number,
  loadingOlder: boolean,
  confirmationKey: string
): void {
  const stick = useRef(true);
  const seenConfirmation = useRef('');
  useLayoutEffect(() => {
    const element = viewportRef.current;
    if (element === null) return;
    const update = (): void => {
      const distance = element.scrollHeight - element.scrollTop - element.clientHeight;
      stick.current = distance < 120;
    };
    update();
    element.addEventListener('scroll', update, { passive: true });
    return () => element.removeEventListener('scroll', update);
  }, [viewportRef]);

  useLayoutEffect(() => {
    const element = viewportRef.current;
    const confirmationAppeared =
      confirmationKey !== '' && seenConfirmation.current !== confirmationKey;
    seenConfirmation.current = confirmationKey;
    if (loadingOlder || element === null) return;
    // 新确认卡是阻塞交互：即使读者上翻过，也要把它带进视口；其余内容只在底部跟随时滚动。
    if (!confirmationAppeared && !stick.current) return;
    element.scrollTop = element.scrollHeight;
    // 确认卡出现/消失也是内容变化：卡片不在 history.items 里，只靠 streamingText/messageCount
    // 无法触发滚动，会把新卡片顶到视口下方。用 submission_id 作为内容键，保持底部跟随。
  }, [viewportRef, streamingText, messageCount, loadingOlder, confirmationKey]);
}

/**
 * 认证后的完整工作区：历史侧栏 + 单会话工作区（消息/输入/回复/控制）。
 *
 * 控制器由页面持有；本组件只把真实快照与动作挂到 `WebchatShell` 的接缝上。
 */
export function ChatWorkspace(props: ChatWorkspaceProps) {
  const { t } = useTranslation();
  const state = useChatWorkspaceState(props);
  const [deleteTarget, setDeleteTarget] = useState<WebchatConversationItem | null>(null);
  // 删除成功后清掉 URL 里的会话参数：否则刷新会回到「会话不存在」的报错面。
  const deleteConversation = (conversationId: string): void => {
    props.conversations
      .remove(conversationId)
      .then((result) => {
        if (!result.deleted) return;
        props.onConversationDeleted?.(conversationId);
        // 被删条目的操作按钮已从 DOM 移除：把焦点交给侧栏常驻的新建入口，不停在 body 上。
        if (typeof document !== 'undefined') {
          document
            .querySelector<HTMLElement>('[data-testid="chat-sidebar-new"]')
            ?.focus();
        }
      })
      .catch((error: unknown) => props.onActionFailure(error));
  };
  useActiveConversationRead(props.notifications, state.conversationId);
  useTerminalRunRefresh(state.conversationId, state.run, props.conversations);
  const confirmationKey = state.run?.confirmation?.submission_id ?? '';
  useStickToBottom(
    state.messages.viewportRef,
    state.streaming?.text ?? '',
    state.messages.history.items.length,
    state.messages.history.loadingOlder,
    confirmationKey
  );
  const selectionLoading =
    state.selection.loading ||
    (props.expectedConversationId !== null && state.conversationId === null);
  const hasMessages = state.messages.history.items.length > 0;
  return (
    <>
      <WebchatShell
        entry={props.entry}
        conversations={props.conversations}
        unreadCounts={props.notifications.snapshot.unreadByConversation}
        messageViewportRef={state.messages.viewportRef}
        messageArea={
          <ChatMessageArea
            conversationId={state.conversationId}
            loading={selectionLoading}
            messages={state.messages}
            run={state.run}
            streaming={state.streaming}
            connection={state.connection}
            confirmation={state.confirmation}
            confirmationMessageId={state.confirmationMessageId}
            draftConfirmation={state.draftConfirmation}
            runEvents={props.runEvents}
            onRetryHistory={state.actions.retryHistory}
            onDownloadAttachment={state.actions.downloadAttachment}
          />
        }
        composer={
          <ChatComposerSurface
            disabled={!props.config.ready}
            loading={selectionLoading && hasMessages}
            policy={props.config.snapshot.webchat}
            pendingSend={props.pendingSend}
            run={state.run}
            stop={state.stop}
            onTextChange={state.changeDraft}
            onSend={state.actions.sendNow}
          />
        }
        onDeleteConversation={(conversationId) =>
          setDeleteTarget(
            props.conversations.snapshot.index.items.find(
              (item) => item.conversation_id === conversationId
            ) ?? null
          )
        }
        onActionFailure={props.onActionFailure}
      />
      {deleteTarget === null ? null : (
        <Modal
          centered
          visible
          title={t('chat.sidebar.deleteConfirmTitle')}
          data-testid="chat-sidebar-delete-dialog"
          onCancel={() => setDeleteTarget(null)}
          footer={
            <div className="chat-sidebar-delete-actions">
              <Button
                data-testid="chat-sidebar-delete-cancel"
                onClick={() => setDeleteTarget(null)}
              >
                {t('common.cancel')}
              </Button>
              <Button
                type="danger"
                theme="solid"
                data-testid="chat-sidebar-delete-confirm"
                onClick={() => {
                  const target = deleteTarget.conversation_id;
                  setDeleteTarget(null);
                  deleteConversation(target);
                }}
              >
                {t('chat.sidebar.deleteConfirmOk')}
              </Button>
            </div>
          }
        >
          <p data-testid="chat-sidebar-delete-content">
            {t('chat.sidebar.deleteConfirmContent', { title: deleteTarget.title })}
          </p>
        </Modal>
      )}
    </>
  );
}

interface ChatPageSurfaceProps {
  view: ChatPageView;
  submitting: boolean;
  /** 会话删除成功：清掉 URL 里的会话参数（Router 上下文只在这一层保证存在）。 */
  onConversationDeleted?(conversationId: string): void;
  /** TASK-078 的选择错误（越权/不存在）：按 TASK-077 的页面门控收敛成显式失败面。 */
  selectionErrorCode: string | null;
  workspace: ChatWorkspacePorts;
  onActionFailure(error: unknown): void;
  onTokenSubmit(token: string): Promise<void>;
  onRetryConfig(): void;
  onRetryResolution(): void;
  onRetrySelection(): void;
}

function ChatPageLoading() {
  const { t } = useTranslation();
  return (
    <div className="chat-page-loading" data-testid="chat-page-loading">
      <Spin size="large" />
      <Typography.Text>{t('chat.page.loading')}</Typography.Text>
    </div>
  );
}

function ChatPageFailure(props: { message: string; onRetry(): void }) {
  const { t } = useTranslation();
  return (
    <div className="chat-page-failure" data-testid="chat-page-failure">
      <Banner type="danger" description={props.message} />
      <Button onClick={props.onRetry}>{t('common.retry')}</Button>
    </div>
  );
}

function ChatPageNotice(props: { message: string }) {
  return (
    <div className="chat-page-notice" data-testid="chat-page-notice">
      <Empty description={props.message} />
    </div>
  );
}

/** 工作区视图：真实装配（控制器由页面持有）；选择失败按 TASK-077 门控收敛成显式失败面。 */
function ChatWorkspaceSurface(props: {
  view: Extract<ChatPageView, { kind: 'workspace' }>;
  selectionErrorCode: string | null;
  workspace: ChatWorkspacePorts;
  onConversationDeleted?(conversationId: string): void;
  onActionFailure(error: unknown): void;
  onRetrySelection(): void;
}) {
  const { t } = useTranslation();
  if (props.selectionErrorCode !== null) {
    return (
      <ChatPageFailure
        message={t(conversationErrorKey(props.selectionErrorCode))}
        onRetry={props.onRetrySelection}
      />
    );
  }
  const workspace = props.workspace;
  return (
    <ChatWorkspace
      entry={props.view.entry}
      client={workspace.client}
      auth={workspace.auth}
      config={workspace.config}
      conversations={workspace.conversations}
      notifications={workspace.notifications}
      runEvents={workspace.runEvents}
      pendingSend={workspace.pendingSend}
      expectedConversationId={props.view.conversationId}
      onConversationDeleted={props.onConversationDeleted}
      onActionFailure={props.onActionFailure}
    />
  );
}

function ChatPageSurface(props: ChatPageSurfaceProps) {
  const { t } = useTranslation();
  switch (props.view.kind) {
    case 'token-access':
      return (
        <TokenAccess
          submitting={props.submitting}
          errorCode={props.view.errorCode}
          onSubmit={props.onTokenSubmit}
          onClear={NOOP}
        />
      );
    case 'config-loading':
    case 'entry-loading':
    case 'conversation-loading':
      return <ChatPageLoading />;
    case 'config-failed':
      return (
        <ChatPageFailure message={t('chat.page.configFailed')} onRetry={props.onRetryConfig} />
      );
    case 'entry-failed':
      return (
        <ChatPageFailure message={t('chat.page.entryFailed')} onRetry={props.onRetryResolution} />
      );
    case 'entry-empty':
      return <ChatPageNotice message={t('chat.page.entryEmpty')} />;
    case 'entry-required':
      return <ChatPageNotice message={t('chat.page.entryRequired')} />;
    case 'entry-unauthorized':
      return <ChatPageNotice message={t('chat.page.entryUnauthorized')} />;
    case 'conversation-unavailable':
      return (
        <ChatPageFailure
          message={t(conversationErrorKey(props.view.errorCode))}
          onRetry={props.onRetryResolution}
        />
      );
    case 'workspace':
      return (
        <ChatWorkspaceSurface
          view={props.view}
          selectionErrorCode={props.selectionErrorCode}
          workspace={props.workspace}
          onConversationDeleted={props.onConversationDeleted}
          onActionFailure={props.onActionFailure}
          onRetrySelection={props.onRetrySelection}
        />
      );
  }
}

/**
 * `/chat/:entryId?` 的页面元素：自己的布局与认证初始化，管理 Console 的 `RequireAuth`/`AppLayout`
 * 不参与其中。挂载时探测 `/me`；认证与配置就绪后按 URL 解析入口与会话，落地后装配完整工作区。
 */
export default function ChatPage() {
  const { t } = useTranslation();
  const client = useMemo(() => createWebchatClient(), []);
  const auth = useChatAuth(client);
  const config = useClientConfig(client, auth);
  const registerIdentityCleanup = auth.registerIdentityCleanup;
  const identitySignal = auth.identitySignal;
  const bootstrap = useMemo(
    () =>
      createChatPageBootstrap({
        client,
        identity: { registerIdentityCleanup, identitySignal }
      }),
    [client, registerIdentityCleanup, identitySignal]
  );
  const snapshot = useSyncExternalStore(
    bootstrap.subscribe,
    bootstrap.snapshot,
    bootstrap.snapshot
  );
  const [searchParams, setSearchParams] = useSearchParams();
  const handleConversationDeleted = useCallback(
    (conversationId: string): void => {
      // 删除成功后清掉 URL 参数：否则刷新会回到「会话不存在」的报错面。
      setSearchParams(
        (previous) => {
          if (previous.get('conversation') !== conversationId) return previous;
          const next = new URLSearchParams(previous);
          next.delete('conversation');
          return next;
        },
        { replace: true }
      );
    },
    [setSearchParams]
  );
  const params = useParams<{ entryId?: string }>();
  const selection = useMemo(
    () => parseChatRoute(params.entryId, searchParams),
    [params.entryId, searchParams]
  );
  const workspaceTabs = useWorkspaceTabs();
  const onTasks = workspaceTabs.onTasks;
  const restore = auth.restore;

  useEffect(() => {
    void restore();
  }, [restore]);

  // CHAT 路由固定占满视口：页面本身不滚动，唯一滚动视口是消息区。
  // 部分浏览器在窗口/扩展横幅变化后会把根节点撑高，导致整页可上滚；这里锁住文档滚动并复位。
  useLayoutEffect(() => {
    if (typeof document === 'undefined') return;
    const root = document.documentElement;
    root.classList.add('chat-route-active');
    window.scrollTo(0, 0);
    return () => root.classList.remove('chat-route-active');
  }, []);

  // 端口只暴露稳定引用（控制器方法引用在页面生命周期内稳定），避免每渲染重建状态服务。
  const limitsPort = useMemo<ConversationLimitsPort>(() => ({ limits: config.limits }), [config.limits]);
  const conversations = useConversations(client, auth, limitsPort, MAX_SCOPED_CONVERSATIONS);
  const conversationsRef = useRef(conversations);
  conversationsRef.current = conversations;
  const pendingSendLimits = useMemo<PendingSendLimitsPort>(
    () => ({ limits: config.limits }),
    [config.limits]
  );
  const pendingSendView = useMemo<PendingSendViewPort>(
    () => ({
      conversationId: () => conversationsRef.current.snapshot.selection.conversationId,
      viewSignal: () => conversationsRef.current.viewSignal()
    }),
    []
  );
  const entryId = snapshot.entry?.entry_id ?? null;
  const pendingSendDeps = useMemo<PendingSendDeps>(
    () => ({
      entryId: entryId ?? '',
      client,
      limits: pendingSendLimits,
      view: pendingSendView,
      identity: { registerIdentityCleanup }
    }),
    [entryId, client, pendingSendLimits, pendingSendView, registerIdentityCleanup]
  );
  const pendingSend = usePendingSend(pendingSendDeps);
  const runEvents = useRunEvents(conversations, config, auth, MAX_SCOPED_RUNS);

  const [actionFailure, setActionFailure] = useState<string | null>(null);
  const onActionFailure = useCallback(
    (error: unknown): void => {
      if (error instanceof AttachmentUnavailableError) {
        // 附件失效是单条附件的局部事实：统一 Tips 的顶部居中自动消失轻提示，不占整页置顶 Banner。
        Tips.error(t('chat.thread.attachmentUnavailable'));
        return;
      }
      setActionFailure(webchatErrorCode(error));
    },
    [t]
  );
  const notificationActivity = useMemo<NotificationActivityPort>(
    () => ({
      foreground: () => {
        fireAndForget(conversationsRef.current.refresh());
      }
    }),
    []
  );
  // `config` 控制器每次渲染都是新对象；`newConnectionConfig` 是稳定方法，建流时才读取当前投影。
  const newConnectionConfig = config.newConnectionConfig;
  const notificationStream = useMemo<NotificationStreamPort>(
    () => createNotificationStreamPort({ newConnectionConfig }),
    [newConnectionConfig]
  );
  const notificationOptions = useMemo<NotificationsOptions>(
    () => ({
      maxItems: MAX_NOTIFICATION_ITEMS,
      activity: notificationActivity,
      onFailure: onActionFailure,
      stream: notificationStream
    }),
    [notificationActivity, notificationStream, onActionFailure]
  );
  const notifications = useNotifications(client, config, auth, notificationOptions);

  // 任务 Tab 不解析对话入口：URL 里没有 entryId，重新解析会把正在运行/已就绪的会话选择清空，
  // 切 Tab 就会断流。对话选择只在回到对话路由时按 URL 重新核对。
  const resolutionNeeded =
    !onTasks &&
    chatPageResolutionNeeded({
      auth: auth.snapshot,
      config: config.snapshot,
      bootstrap: snapshot,
      selection
    });

  useEffect(() => {
    if (!resolutionNeeded) return;
    void bootstrap.resolve(selection);
  }, [resolutionNeeded, bootstrap, selection]);

  const entryPhase = snapshot.entryPhase;
  const appliedSelection = snapshot.appliedSelection;

  useEffect(() => {
    if (entryPhase !== 'ready' || entryId === null || appliedSelection === null) return;
    // 入口索引 → URL 会话：顺序在页面上显式（选择需要入口已绑定）；失败面由快照/侧栏展示。
    fireAndForget(
      conversationsRef.current
        .open(entryId)
        .then(() => conversationsRef.current.select(appliedSelection.conversationId))
    );
  }, [entryPhase, entryId, appliedSelection]);

  const submitToken = useCallback(
    async (token: string): Promise<void> => {
      await auth.exchangeToken(token);
    },
    [auth.exchangeToken]
  );

  const view = chatPageView({
    auth: auth.snapshot,
    config: config.snapshot,
    bootstrap: snapshot
  });

  const retrySelection = useCallback((): void => {
    const target = conversationsRef.current.snapshot.selection.conversationId;
    if (target === null) return;
    fireAndForget(conversationsRef.current.select(target));
  }, []);

  const tabsVisible = chatTabsVisible({
    auth: auth.snapshot,
    config: config.snapshot
  });
  // 对话面始终构造：切到任务 Tab 时只隐藏，不卸载控制器（正在输出的回答必须继续）。
  const conversationSurface = (
    <ChatPageSurface
      view={view}
      submitting={auth.snapshot.state === 'exchanging'}
      selectionErrorCode={conversations.snapshot.selection.errorCode}
      workspace={{
        client,
        auth,
        config,
        conversations,
        notifications,
        runEvents,
        pendingSend
      }}
      onConversationDeleted={handleConversationDeleted}
      onActionFailure={onActionFailure}
      onTokenSubmit={submitToken}
      onRetryConfig={() => {
        void config.retry();
      }}
      onRetryResolution={() => {
        void bootstrap.retry();
      }}
      onRetrySelection={retrySelection}
    />
  );

  return (
    <div className="chat-page" data-testid="chat-page" data-workspace-tab={onTasks ? 'tasks' : 'conversation'}>
      {actionFailure === null ? null : (
        <div className="chat-page-notice" data-testid="chat-action-failure">
          <Banner
            type="danger"
            description={t(chatActionFailureKey(actionFailure))}
            onClose={() => setActionFailure(null)}
          />
        </div>
      )}
      {tabsVisible ? (
        <WebchatWorkspaceTabs
          active={onTasks ? 'tasks' : 'conversation'}
          onSelect={workspaceTabs.selectTab}
          conversation={conversationSurface}
          tasks={
            onTasks ? (
              <WebchatTaskCenterPage
                scheduleId={workspaceTabs.scheduleId}
                onOpenConversation={workspaceTabs.openConversation}
              />
            ) : null
          }
        />
      ) : (
        conversationSurface
      )}
    </div>
  );
}
