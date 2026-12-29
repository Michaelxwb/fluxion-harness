import { useContext, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';

import type { NotificationsController } from '../hooks/useNotifications';
import { backgroundTaskPath } from '../task-center/taskCenterRoute';
import type { WebchatConversationDetail, WebchatHistoryMessage, WebchatNotification } from '../types';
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
  unreadId?: string;
  signal: AbortSignal;
  markRead(notificationId: string): void;
}

function TaskResultLink({ taskId, unreadId, signal, markRead }: TaskResultLinkProps) {
  const { t } = useTranslation();
  const visible = useContext(ConversationPanelVisible);
  const ref = useRef<HTMLAnchorElement>(null);
  useLayoutEffect(() => {
    if (!visible || !unreadId || !ref.current) return;
    return observeTaskResult(ref.current, signal, () => markRead(unreadId));
  }, [visible, unreadId, signal, markRead]);
  return (
    <li className="chat-task-result">
      <Link ref={ref} className="chat-message-link" to={backgroundTaskPath(taskId)}>
        {t('chat.thread.taskResult', { id: taskId.slice(0, 8) })}
      </Link>
    </li>
  );
}

/** 历史加载后才到达的结果也要保留。只记本视图已展示的任务与 Run，不缓存通知或已读状态。 */
function useLiveResults(signal: AbortSignal, live: ReadonlyMap<string, WebchatNotification>) {
  const [saved, setSaved] = useState<{ signal: AbortSignal; tasks: Map<string, string> }>();
  const tasks = useMemo(() => {
    const previous = saved?.signal === signal ? saved.tasks : undefined;
    if (previous && [...live.keys()].every(id => previous.has(id))) return previous;
    const next = new Map(previous);
    for (const [id, item] of live) next.set(id, item.run_id);
    return next;
  }, [signal, live, saved]);
  useLayoutEffect(() => {
    if (tasks !== saved?.tasks && (tasks.size || saved)) setSaved({ signal, tasks });
  }, [signal, tasks, saved]);
  return tasks;
}

/** 每个任务只挂在所属 Run 的最后一条已加载消息之后。仅实时窗口中的未读通知可触发标读。 */
export function useTaskResultLinks(
  conversation: WebchatConversationDetail | null,
  messages: readonly WebchatHistoryMessage[],
  notifications: NotificationsController,
  signal: AbortSignal,
  history: Readonly<Record<string, string[]>>
) {
  const { items, synchronized } = notifications.snapshot;
  const { markRead } = notifications;
  const anchors = useMemo(() => new Map(messages.map(m => [m.run_id, m.event_id])), [messages]);
  const live = useMemo(() => {
    const results = new Map<string, WebchatNotification>();
    for (const item of items) {
      if (item.kind === 'TASK_RESULT' && item.task_id && anchors.has(item.run_id) &&
          item.conversation_id === conversation?.conversation_id && item.agent_id === conversation.agent_id) {
        results.set(item.task_id, item);
      }
    }
    return results;
  }, [anchors, items, conversation]);
  const received = useLiveResults(signal, live);
  return useMemo(() => {
    const byEvent = new Map<string, ReactNode[]>();
    if (!conversation || signal.aborted) return { byEvent, count: 0 };
    const tasks = new Map<string, string>();
    for (const runId of anchors.keys()) {
      for (const id of history[runId] ?? []) tasks.set(id, runId);
    }
    for (const [id, runId] of received) tasks.set(id, runId);
    let count = 0;
    for (const [taskId, runId] of tasks) {
      const anchor = anchors.get(runId);
      if (!anchor) continue;
      const item = live.get(taskId);
      const links = byEvent.get(anchor) ?? [];
      links.push(
        <TaskResultLink
          key={taskId} taskId={taskId} signal={signal} markRead={markRead}
          unreadId={synchronized && item?.read_at === null ? item.id : undefined}
        />
      );
      byEvent.set(anchor, links);
      count++;
    }
    return { byEvent, count };
  }, [conversation, anchors, history, received, live, synchronized, signal, markRead]);
}
