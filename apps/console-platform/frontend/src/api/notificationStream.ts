/**
 * 每用户通知 SSE 的浏览器读取层：fetch 流 + 共享帧解析器。
 *
 * 为什么不用 `EventSource`：CHAT 资源请求必须携带验证后的 `X-Chat-Context`，而
 * `EventSource` 不能设置请求头；用 `EventSource` 会稳定拿到 422 再退回轮询，等于
 * SSE 从未生效。这里用同源 `fetch` 流，Cookie 自动携带，上下文/追踪头走共享接缝。
 *
 * 边界：本模块只读 HTTP 流、解析公开帧并把完整 `WebchatNotification` 交给控制器；
 * 不写状态、不排定时器、不拼文案。断流/坏帧显式 `onError`，由控制器回退有界轮询。
 */

import { CHAT_CONTEXT_HEADER, notifyChatUnauthorized } from './authScope';
import {
  createSseFrameParser,
  eventStreamHeaders,
  isWebchatStreamAuthError,
  streamErrorFromResponse,
  type SseFrame
} from './stream';
import type { WebchatNotification } from '../modules/webchat/types';

export interface NotificationStreamHandlers {
  onReady(): void;
  onNotification(notification: WebchatNotification, unreadCount: number): void;
  onError(error?: unknown): void;
}

export interface NotificationStreamHandle {
  close(): void;
}

export interface NotificationStreamPort {
  open(afterSeq: number, handlers: NotificationStreamHandlers): NotificationStreamHandle;
}

/** 只依赖配置控制器的新连接投影；测试可注入同形对象。 */
export interface NotificationStreamConfigPort {
  newConnectionConfig(): {
    transport: { sse_event_max_bytes: number };
  };
}

export const NOTIFICATION_STREAM_PATH = '/api/v1/webchat/notifications/stream';

/** 解析一帧通知：形状不符显式失败，不把坏载荷交给 UI。 */
export function notificationFrame(
  data: string
): { notification: WebchatNotification; unreadCount: number } {
  const parsed: unknown = JSON.parse(data);
  if (typeof parsed !== 'object' || parsed === null) {
    throw new Error('notification frame must be an object');
  }
  const body = parsed as { notification?: unknown; unread_count?: unknown };
  const notification = body.notification as WebchatNotification | undefined;
  const unreadCount = body.unread_count;
  if (
    typeof notification !== 'object' ||
    notification === null ||
    typeof notification.id !== 'string' ||
    !notification.id ||
    !Number.isSafeInteger(notification.seq) ||
    notification.seq <= 0 ||
    typeof notification.conversation_id !== 'string' ||
    typeof notification.run_id !== 'string' ||
    !(notification.read_at === null || typeof notification.read_at === 'string')
  ) {
    throw new Error('notification frame is missing its typed DTO');
  }
  if (typeof unreadCount !== 'number' || !Number.isSafeInteger(unreadCount) || unreadCount < 0) {
    throw new Error('notification frame has an invalid unread_count');
  }
  return { notification, unreadCount };
}

function notificationParser(
  handlers: NotificationStreamHandlers,
  signal: AbortSignal,
  maxFrameBytes: number
) {
  let ready = false;
  function onFrame(frame: SseFrame): void {
    if (signal.aborted) return;
    if (!ready) {
      if (frame.event !== 'ready' || frame.cursor !== null || !/^\{\s*\}$/.test(frame.data.trim())) {
        throw new Error('invalid notification ready frame');
      }
      ready = true;
      handlers.onReady();
      return;
    }
    if (frame.event !== 'notification') throw new Error('unexpected notification event');
    const { notification, unreadCount } = notificationFrame(frame.data);
    if (notification.seq !== frame.cursor) throw new Error('notification cursor mismatch');
    handlers.onNotification(notification, unreadCount);
  }
  return createSseFrameParser({ maxFrameBytes, onFrame });
}

async function consumeNotifications(
  afterSeq: number,
  handlers: NotificationStreamHandlers,
  signal: AbortSignal,
  config: NotificationStreamConfigPort
): Promise<void> {
  const parser = notificationParser(handlers, signal, config.newConnectionConfig().transport.sse_event_max_bytes);
  const headers = eventStreamHeaders(0);
  if (!headers[CHAT_CONTEXT_HEADER]) throw new Error('CHAT context missing');
  const response = await fetch(`${NOTIFICATION_STREAM_PATH}?after_seq=${afterSeq}&live=1`, {
    method: 'GET', credentials: 'same-origin', cache: 'no-store', headers, signal
  });
  if (!response.ok) throw await streamErrorFromResponse(response);
  const reader = response.body?.getReader();
  if (!reader) throw new Error('notification stream has no body');
  while (!signal.aborted) {
    const chunk = await reader.read();
    if (chunk.done) {
      parser.end();
      throw new Error('notification stream ended');
    }
    parser.push(chunk.value);
  }
}

export function createNotificationStreamPort(
  config: NotificationStreamConfigPort
): NotificationStreamPort {
  return {
    open(afterSeq, handlers) {
      const controller = new AbortController();
      const close = () => controller.abort();
      void consumeNotifications(afterSeq, handlers, controller.signal, config).catch((error: unknown) => {
        if (controller.signal.aborted) return;
        close();
        if (isWebchatStreamAuthError(error)) notifyChatUnauthorized();
        handlers.onError(error);
      });
      return { close };
    }
  };
}
