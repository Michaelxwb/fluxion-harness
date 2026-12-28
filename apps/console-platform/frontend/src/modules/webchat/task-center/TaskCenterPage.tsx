/**
 * WebChat 任务中心页面（design frontend §3.2、§3.3 CMP-01/CMP-02、§3.5；TASK-027/TASK-005）。
 *
 * 容器职责：把同一份 typed client 注入到定时任务/后台任务/产物控制器，把路由
 * （`/chat/tasks/:scheduleId`、`?view=pending`、`?view=background&taskId=`）与用户动作接到
 * 控制器上。展示层不碰 HTTP、不读 URL。
 *
 * 读取时机：本组件只在任务 Tab 可见时挂载（TASK-026 的 Tab 壳保证），首屏读取是「用户切到
 * 任务 Tab」的直接结果；其余读取都由用户动作触发（切分组、翻页、打开详情、子任务翻页、
 * 点下载、点刷新）——没有定时器、没有 SSE、切走即卸载。
 */

import { Button, Typography } from '@douyinfe/semi-ui';
import { useEffect, useMemo, useSyncExternalStore, type ReactNode } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { CHAT_AUTH_SCOPE, chatContextForScope } from '../../../api/authScope';
import { createActionsController } from './actionsState';
import { BackgroundTaskDetailPanel } from './BackgroundTaskDetailPanel';
import { BackgroundTaskListPanel } from './BackgroundTaskListPanel';
import {
  createBackgroundTaskDetailController,
  createBackgroundTaskListController,
  emptyBackgroundTaskDetailState
} from './backgroundState';
import { createPendingController } from './pendingState';
import { PendingPanel } from './PendingPanel';
import { createTaskCenterClient } from '../services/taskCenterApi';
import { createArtifactDownloadController } from './artifactDownload';
import { ScheduleDetailPanel } from './ScheduleDetailPanel';
import { ScheduleListPanel, TaskCenterBadge } from './ScheduleListPanel';
import {
  createScheduleDetailController,
  createScheduleListController,
  emptyScheduleDetailState
} from './taskCenterState';
import { parseTaskCenterQuery } from './taskCenterRoute';

export interface WebchatTaskCenterPageProps {
  /** `/chat/tasks/:scheduleId` 的深链目标；列表态为 null。 */
  scheduleId?: string | null;
  /** `pending` = 待处理过滤视图（`/chat/tasks?view=pending`）；列表态为 null。 */
  view?: 'pending' | null;
  /** 回到对话：复用离开任务前的入口/会话位置，可额外合并 `draft` 等导航参数。 */
  onOpenConversation(extra?: Readonly<Record<string, string>>): void;
}

type TaskCenterGroup = 'schedule' | 'background';

/** 分组标题的静态词条键：保留字面量，i18n 死键扫描才能看见动态枚举。 */
const GROUP_TITLE_KEYS: Record<TaskCenterGroup, string> = {
  schedule: 'chat.taskCenter.group.schedule',
  background: 'chat.taskCenter.group.background'
};

/** 两个分组共用同一条 `/chat/tasks` 路由；分组只是页面内视图，不是新路由。 */
function TaskCenterGroups(props: {
  active: TaskCenterGroup;
  onSelect(group: TaskCenterGroup): void;
}) {
  const { t } = useTranslation();
  return (
    <div
      className="chat-task-center-groupbar"
      role="tablist"
      aria-label={t('chat.taskCenter.label')}
    >
      {(['schedule', 'background'] as const).map((group) => (
        <button
          key={group}
          type="button"
          role="tab"
          aria-selected={props.active === group}
          className={`chat-task-center-group${props.active === group ? ' is-active' : ''}`}
          data-testid={`chat-task-center-group-${group}`}
          onClick={() => props.onSelect(group)}
        >
          {t(GROUP_TITLE_KEYS[group])}
        </button>
      ))}
    </div>
  );
}

function createViews() {
  const port = createTaskCenterClient({ includeAgents: true });
  const downloads = createArtifactDownloadController({ port });
  return {
    list: createScheduleListController({ port }),
    detail: createScheduleDetailController({ port, onExecutionChange: downloads.reset }),
    backgroundList: createBackgroundTaskListController({ port }),
    backgroundDetail: createBackgroundTaskDetailController({ port, onExecutionChange: downloads.reset }),
    downloads,
    pending: createPendingController({ port }),
    actions: createActionsController({ port })
  };
}

type Views = ReturnType<typeof createViews>;

function PendingView({ pending, actions, list }: Pick<Views, 'pending' | 'actions' | 'list'>) {
  const navigate = useNavigate();
  const { t } = useTranslation();
  const state = useSyncExternalStore(pending.subscribe, pending.snapshot);
  useEffect(() => {
    void pending.setAgentId(list.snapshot().filters.agentId);
    return () => pending.invalidate();
  }, [pending, list]);

  return (
    <section className="chat-task-center">
      <header className="chat-task-center-header">
        <Button onClick={() => navigate('/chat/tasks')} data-testid="task-center-pending-back">
          {t('chat.taskCenter.detail.back')}
        </Button>
        <TaskCenterBadge badges={state.badges} errorCode={state.badgesErrorCode} />
      </header>
      <PendingPanel
        state={state}
        onRespond={(id, response, key) => void pending.respond(id, response, key)}
        onRefresh={() => void pending.refresh()}
        onPage={(page) => void pending.setPage(page)}
        onResume={(id) => void actions.run(id, 'resume', { idempotencyKey: `resume-${id}` })}
        onOpenSchedule={(id) => navigate(`/chat/tasks/${id}`)}
      />
    </section>
  );
}

function ScheduleView(props: {
  views: Views;
  scheduleId: string;
  onOpenConversation: WebchatTaskCenterPageProps['onOpenConversation'];
}) {
  const navigate = useNavigate();
  const { detail, list, downloads, actions } = props.views;
  const { scheduleId } = props;
  const agentId = list.snapshot().filters.agentId;
  const state = useSyncExternalStore(detail.subscribe, detail.snapshot);
  const files = useSyncExternalStore(downloads.subscribe, downloads.snapshot);
  const actionState = useSyncExternalStore(actions.subscribe, actions.snapshot);
  useEffect(() => {
    void detail.open(scheduleId, agentId);
    return () => detail.invalidate();
  }, [scheduleId, agentId, detail]);

  return (
    <ScheduleDetailPanel
      state={state.scheduleId === scheduleId ? state : emptyScheduleDetailState()}
      downloads={files}
      onBack={() => navigate('/chat/tasks')}
      onRefresh={() => void detail.refresh()}
      onFirePage={(page) => void detail.loadFires(page)}
      onOpenExecution={(id) => void detail.openExecution(id)}
      onCloseExecution={() => detail.closeExecution()}
      onDownloadArtifact={downloads.download}
      actions={{
        state: actionState,
        onAction: (action, scope) => void actions.run(scheduleId, action, {
          scope, idempotencyKey: `${action}-${scheduleId}`
        }),
        onRecreate: () => props.onOpenConversation(),
        onEdit: () => {
          const name = state.detail?.name ?? '';
          props.onOpenConversation({ draft: `修改任务 ${name}：` });
        }
      }}
      onOpenPending={() => navigate('/chat/tasks?view=pending')}
    />
  );
}

function BackgroundView(props: {
  views: Views;
  taskId: string;
  onOpen(taskId?: string): void;
}) {
  const { backgroundDetail: detail, downloads } = props.views;
  const state = useSyncExternalStore(detail.subscribe, detail.snapshot);
  const files = useSyncExternalStore(downloads.subscribe, downloads.snapshot);
  useEffect(() => {
    void detail.open(props.taskId);
    return () => detail.invalidate();
  }, [props.taskId, detail]);

  return (
    <BackgroundTaskDetailPanel
      state={state.taskId === props.taskId ? state : emptyBackgroundTaskDetailState()}
      downloads={files}
      agents={props.views.backgroundList.snapshot().agents}
      onBack={() => props.onOpen()}
      onBackToParent={props.onOpen}
      onRefresh={detail.refresh}
      onChildPage={detail.loadChildrenPage}
      onSelectChild={detail.selectChild}
      onClearChild={detail.clearChild}
      onRetryChild={detail.retryChild}
      onDownloadArtifact={downloads.download}
    />
  );
}

function BackgroundList(props: {
  list: Views['backgroundList'];
  onOpen(taskId: string): void;
}) {
  const { list } = props;
  const state = useSyncExternalStore(list.subscribe, list.snapshot);
  useEffect(() => {
    void list.load();
    return () => list.invalidate();
  }, [list]);
  return (
    <BackgroundTaskListPanel
      state={state}
      agents={state.agents}
      onOpen={props.onOpen}
      onPage={list.setPage}
      onPageSizeChange={list.setPageSize}
      onAgentChange={(agentId) => void list.setFilter({ agentId })}
      onRefresh={list.refresh}
    />
  );
}

function ScheduleList({ list }: Pick<Views, 'list'>) {
  const navigate = useNavigate();
  const state = useSyncExternalStore(list.subscribe, list.snapshot);
  useEffect(() => {
    void list.load();
    return () => list.invalidate();
  }, [list]);
  return (
    <ScheduleListPanel
      onOpenPending={() => navigate('/chat/tasks?view=pending')}
      state={state}
      agents={state.agents}
      onRefresh={list.refresh}
      onOpen={(id) => navigate(`/chat/tasks/${id}`)}
      onAgentChange={(agentId) => void list.setFilter({ agentId })}
      onPageChange={list.setPage}
      onPageSizeChange={list.setPageSize}
    />
  );
}

export function WebchatTaskCenterPage(props: WebchatTaskCenterPageProps): ReactNode {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const scheduleId = props.scheduleId ?? null;
  const route = parseTaskCenterQuery(location.search, scheduleId);
  const context = chatContextForScope(CHAT_AUTH_SCOPE);
  const views = useMemo(createViews, [context]);
  useEffect(() => () => {
    for (const view of Object.values(views)) view.dispose();
  }, [views]);

  const openBackground = (taskId?: string) => {
    views.downloads.reset();
    const target = taskId === undefined ? '' : `&taskId=${encodeURIComponent(taskId)}`;
    navigate(`/chat/tasks?view=background${target}`);
  };
  if (route.pending || props.view === 'pending') {
    return <PendingView pending={views.pending} actions={views.actions} list={views.list} />;
  }
  if (scheduleId !== null) {
    return (
      <ScheduleView views={views} scheduleId={scheduleId} onOpenConversation={props.onOpenConversation} />
    );
  }
  if (route.backgroundTaskId !== null) {
    return (
      <BackgroundView
        views={views} taskId={route.backgroundTaskId} onOpen={openBackground}
      />
    );
  }
  return (
    <div className="chat-task-center-shell">
      <header className="chat-task-center-page-header">
        <Typography.Title heading={4}>{t('chat.taskCenter.label')}</Typography.Title>
      </header>
      <TaskCenterGroups
        active={route.background ? 'background' : 'schedule'}
        onSelect={(group) => navigate(group === 'background' ? '/chat/tasks?view=background' : '/chat/tasks')}
      />
      {route.background ? (
        <BackgroundList list={views.backgroundList} onOpen={openBackground} />
      ) : (
        <ScheduleList list={views.list} />
      )}
    </div>
  );
}
