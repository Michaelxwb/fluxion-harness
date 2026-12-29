import { useContext, useLayoutEffect, useMemo, useRef, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';

import type { NotificationsController } from '../hooks/useNotifications';
import { backgroundTaskPath } from '../task-center/taskCenterRoute';
import type { WebchatConversationDetail, WebchatHistoryMessage } from '../types';
import { ConversationPanelVisible } from './WebchatWorkspaceTabs';

const MIN_VISIBLE_RATIO = 0.5;

/** 观察结果入口本身，滚动区外、切换视图后排队的回调均不算已读。 */
function observeTaskResult(link: HTMLElement, signal: AbortSignal, onVisible: () => void) {
  let active = true;
  const observer = new IntersectionObserver(entries => {
    if (!active || signal.aborted || document.visibilityState !== 'visible') return;
    const latest = entries[entries.length - 1];
    if (!latest?.isIntersecting || latest.intersectionRatio < MIN_VISIBLE_RATIO) return;
    observer.disconnect();
    active = false;
    onVisible();
  }, { threshold: MIN_VISIBLE_RATIO });
  observer.observe(link);
  return () => {
    active = false;
    observer.disconnect();
  };
}

interface TaskResultLinkProps {
  taskId: string;
  notificationId: string;
  unread: boolean;
  signal: AbortSignal;
  markRead(notificationId: string): void;
}

function TaskResultLink({ taskId, notificationId, unread, signal, markRead }: TaskResultLinkProps) {
  const { t } = useTranslation();
  const visible = useContext(ConversationPanelVisible);
  const ref = useRef<HTMLAnchorElement>(null);
  useLayoutEffect(() => {
    if (!visible || !unread || !ref.current) return;
    return observeTaskResult(ref.current, signal, () => markRead(notificationId));
  }, [visible, unread, notificationId, signal, markRead]);
  return (
    <li className="chat-task-result">
      <Link ref={ref} className="chat-message-link" to={backgroundTaskPath(taskId)}>
        {t('chat.thread.taskResult', { id: taskId.slice(0, 8) })}
      </Link>
    </li>
  );
}

/** 只把已加载 Run 的任务挂在它最后一条真实消息之后，保留已读结果入口。 */
export function useTaskResultLinks(
  conversation: WebchatConversationDetail | null,
  messages: readonly WebchatHistoryMessage[],
  notifications: NotificationsController,
  signal: AbortSignal
) {
  const { items, synchronized } = notifications.snapshot;
  const { markRead } = notifications;
  return useMemo(() => {
    const byEvent = new Map<string, ReactNode[]>();
    let count = 0;
    const results = items.filter(item => item.kind === 'TASK_RESULT' &&
      item.conversation_id === conversation?.conversation_id && item.agent_id === conversation?.agent_id);
    if (!results.length) return { byEvent, count };
    const anchors = new Map(messages.map(message => [message.run_id, message.event_id]));
    for (const item of results) {
      const anchor = anchors.get(item.run_id);
      if (!anchor || !item.task_id) continue;
      const links = byEvent.get(anchor) ?? [];
      links.push(
        <TaskResultLink
          key={item.id} taskId={item.task_id} notificationId={item.id}
          unread={synchronized && item.read_at === null} signal={signal} markRead={markRead}
        />
      );
      byEvent.set(anchor, links);
      count++;
    }
    return { byEvent, count };
  }, [conversation, messages, items, synchronized, signal, markRead]);
}
