/**
 * 后台任务结果摘要（改版）。
 *
 * 用户先看到「成功/失败/部分失败」的结论；有子任务时显示 4/5 环形图与失败项，
 * 无子任务时显示单状态。原始 JSON 不再占据首屏，收进任务名旁的技术信息弹层。
 */

import { Button } from '@douyinfe/semi-ui';
import type { CSSProperties } from 'react';
import { useTranslation } from 'react-i18next';

import type { ExecutionDetail } from '../types';
import { ExecutionFailure } from './ExecutionFailure';
import { resultText, taskFailureReason } from './taskResult';

interface ResultProps {
  detail: ExecutionDetail;
  onLocateFailedChild(taskId: string): void;
}

export function TaskResultSection(props: ResultProps) {
  const { t } = useTranslation();
  const { status } = props.detail;
  return (
    <section className="chat-background-summary-card" data-testid="chat-background-result">
      {status === 'FAILED' ? (
        <ExecutionFailure detail={props.detail} />
      ) : status === 'COMPLETED' || status === 'CANCELLED' ? (
        <TaskSummary {...props} />
      ) : (
        <p className="chat-background-running" data-testid="chat-background-running">
          {t('chat.taskCenter.background.result.running')}
        </p>
      )}
    </section>
  );
}

function TaskSummary({ detail, onLocateFailedChild }: ResultProps) {
  const { t } = useTranslation();
  const hasChildren = detail.children.total > 0;
  const total = detail.counts.total > 0 ? detail.counts.total : detail.children.total;
  const succeeded = Math.max(0, Math.min(detail.counts.succeeded, total));
  const progress = total > 0 ? (succeeded / total) * 100 : 0;

  return (
    <>
      <div className="chat-background-summary-main">
        {hasChildren || detail.status === 'COMPLETED' ? (
          <div
            className={`chat-background-ring${hasChildren ? '' : ' is-single'}`}
            style={{ '--p': hasChildren ? progress : 100 } as CSSProperties}
            aria-label={
              hasChildren
                ? `${succeeded} / ${total} ${t('chat.taskCenter.background.counts.succeeded')}`
                : t('chat.taskCenter.background.single.completed')
            }
          >
            <div className="chat-background-ring-inner">
              {hasChildren ? (
                <>
                  <strong data-testid="chat-background-count-succeeded">{succeeded}</strong>
                  <span>
                    / <span data-testid="chat-background-count-total">{total}</span>{' '}
                    {t('chat.taskCenter.background.counts.succeeded')}
                  </span>
                </>
              ) : (
                <>
                  <strong>✓</strong>
                  <span>{t('chat.taskCenter.background.single.completed')}</span>
                </>
              )}
            </div>
          </div>
        ) : null}
        <SummaryCopy detail={detail} total={total} onLocateFailedChild={onLocateFailedChild} />
      </div>
      {hasChildren ? (
        <BatchProgress counts={detail.counts} total={total} succeeded={succeeded} progress={progress} />
      ) : null}
    </>
  );
}

function SummaryCopy({ detail, total, onLocateFailedChild }: ResultProps & { total: number }) {
  const { t } = useTranslation();
  const failedChild = detail.children.items.find((child) => child.status === 'FAILED');
  const failed = detail.counts.failed;
  let title: string;
  let hint: string;
  if (detail.status === 'CANCELLED') {
    title = t('chat.taskCenter.background.summary.cancelledTitle');
    const count = Math.max(detail.artifact_total, detail.result_artifacts.length);
    hint = count > 0 ? t('chat.taskCenter.background.summary.cancelledHint', { count }) : '';
  } else if (detail.children.total === 0) {
    const result = resultText(detail.result) || t('chat.taskCenter.background.single.noResult');
    title = t('chat.taskCenter.background.single.completed');
    hint = result.length > 220 ? `${result.slice(0, 220)}…` : result;
  } else {
    title = failed > 0
      ? t('chat.taskCenter.background.partialFailureTitle', { total, failed })
      : t('chat.taskCenter.background.summary.completedAll', { total });
    hint = failedChild
      ? t('chat.taskCenter.background.summary.failedChild', {
          label: failedChild.label,
          reason: taskFailureReason(t, failedChild.error_code)
        })
      : failed > 0
        ? t('chat.taskCenter.background.summary.failedOnOtherPage')
        : t('chat.taskCenter.background.summary.completedAllHint');
  }
  return (
    <div className="chat-background-summary-copy">
      <h3>{title}</h3>
      {hint ? <p>{hint}</p> : null}
      {failedChild ? (
        <div className="chat-background-summary-actions">
          <Button size="small" onClick={() => onLocateFailedChild(failedChild.task_id)}>
            {t('chat.taskCenter.background.summary.locateFailed')}
          </Button>
        </div>
      ) : null}
    </div>
  );
}

function BatchProgress(props: {
  counts: ExecutionDetail['counts'];
  total: number;
  succeeded: number;
  progress: number;
}) {
  const { t } = useTranslation();
  const { total, succeeded, progress, counts } = props;
  const failedCount = Math.max(0, counts.failed);
  const cancelled = Math.max(0, counts.cancelled);
  return (
    <>
      <div
        className="chat-background-progress"
        role="img"
        aria-label={`${succeeded} / ${total}`}
      >
        <span className="is-ok" style={{ width: `${progress}%` }} />
        {failedCount > 0 ? (
          <span
            className="is-failed"
            style={{ width: `${Math.min(100 - progress, (failedCount / total) * 100)}%` }}
          />
        ) : null}
      </div>
      <div className="chat-background-legend">
        <span className="is-ok">
          {t('chat.taskCenter.background.counts.succeeded')} {succeeded}
        </span>
        <span className="is-failed" data-testid="chat-background-count-failed">
          {t('chat.taskCenter.background.counts.failed')} {failedCount}
        </span>
        <span>
          {t('chat.taskCenter.background.counts.cancelled')} {cancelled}
        </span>
      </div>
    </>
  );
}
