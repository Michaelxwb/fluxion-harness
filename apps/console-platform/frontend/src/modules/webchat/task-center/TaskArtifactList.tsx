/**
 * 任务产物列表（design frontend §3.3 CMP-20、§3.6、§3.9 API-25；TASK-027）。
 *
 * 展示产物不可变版本引用（name/media_type/size/version/checksum），下载按钮只把 artifact
 * 原样交给注入的控制器——本组件不拼 URL、不发请求、不读 Cookie。每次下载都带
 * `artifact_id + version + checksum`（校验值展示给用户核对）。
 *
 * 失败与成功是两个显式状态：失败显示稳定错误码对应的文案（未知码追加原始 code），
 * 不留「看起来像保存成功」的模糊态。
 */

import { Button, Typography } from '@douyinfe/semi-ui';
import { useTranslation } from 'react-i18next';

import type { TaskArtifact, TaskArtifactDelivery } from '../types';
import {
  artifactErrorKey,
  artifactErrorNeedsCode,
  IDLE_ARTIFACT_DOWNLOAD,
  type ArtifactDownloadState
} from './artifactDownload';
import { DeliveryBadge, DeliveryNone } from './backgroundTaskLabels';

/** 字节数只做二进制单位的可读化；未知/零大小显示 0 B，不猜内容。 */
export function formatBytes(size: number): string {
  if (!Number.isFinite(size) || size <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  let value = size;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const rounded = unit === 0 ? String(Math.trunc(value)) : value.toFixed(1);
  return `${rounded} ${units[unit]}`;
}

export interface TaskArtifactListProps {
  artifacts: readonly TaskArtifact[];
  state: ArtifactDownloadState;
  onDownload(artifact: TaskArtifact): void;
}

export function TaskArtifactList(props: TaskArtifactListProps) {
  const { t } = useTranslation();
  if (props.artifacts.length === 0) {
    return (
      <p className="chat-task-artifacts-empty" data-testid="chat-task-artifacts-empty">
        {t('chat.taskCenter.artifact.empty')}
      </p>
    );
  }
  return (
    <ul className="chat-task-artifacts" data-testid="chat-task-artifacts">
      {props.artifacts.map((artifact) => {
        const entry = props.state.entries[artifact.artifact_id] ?? IDLE_ARTIFACT_DOWNLOAD;
        return (
          <li
            key={`${artifact.artifact_id}:${artifact.version}:${artifact.checksum}`}
            className="chat-task-artifact"
            data-testid="chat-task-artifact"
            data-artifact-id={artifact.artifact_id}
            data-artifact-version={artifact.version}
            data-artifact-checksum={artifact.checksum}
            data-download-phase={entry.phase}
          >
            <div className="chat-task-artifact-main">
              <Typography.Text strong>{artifact.name}</Typography.Text>
              <span className="chat-task-artifact-meta">
                {artifact.media_type} · {formatBytes(artifact.size)}
              </span>
            </div>
            <dl className="chat-task-artifact-facts">
              <div>
                <dt>{t('chat.taskCenter.artifact.version')}</dt>
                <dd data-testid="chat-task-artifact-version">{artifact.version}</dd>
              </div>
              <div>
                <dt>{t('chat.taskCenter.artifact.checksum')}</dt>
                <dd>
                  <code data-testid="chat-task-artifact-checksum">{artifact.checksum}</code>
                </dd>
              </div>
            </dl>
            {artifact.deliveries === undefined ? null : (
              <div
                className="chat-task-artifact-deliveries"
                data-testid="chat-task-artifact-deliveries"
              >
                {artifact.deliveries.length === 0 ? (
                  <DeliveryNone />
                ) : (
                  artifact.deliveries.map((delivery, index) => (
                    <DeliveryBadge
                      key={`${delivery.target_key}:${index}`}
                      delivery={delivery}
                    />
                  ))
                )}
              </div>
            )}
            <div className="chat-task-artifact-actions">
              <Button
                size="small"
                theme="light"
                data-testid="chat-task-artifact-download"
                aria-label={t('chat.taskCenter.artifact.download', { name: artifact.name })}
                loading={entry.phase === 'DOWNLOADING'}
                onClick={() => props.onDownload(artifact)}
              >
                {entry.phase === 'DOWNLOADING'
                  ? t('chat.taskCenter.artifact.downloading')
                  : t('chat.taskCenter.artifact.downloadShort')}
              </Button>
              {entry.phase === 'SAVED' ? (
                <span
                  className="chat-task-artifact-saved"
                  data-testid="chat-task-artifact-saved"
                >
                  {t('chat.taskCenter.artifact.saved')}
                </span>
              ) : null}
              {entry.phase === 'FAILED' ? (
                <span
                  className="chat-task-artifact-error"
                  data-testid="chat-task-artifact-error"
                  role="alert"
                >
                  {t(artifactErrorKey(entry.errorCode))}
                  {artifactErrorNeedsCode(entry.errorCode)
                    ? t('chat.taskCenter.error.codeSuffix', { code: entry.errorCode })
                    : null}
                </span>
              ) : null}
            </div>
          </li>
        );
      })}
    </ul>
  );
}

type ArtifactFileKind = 'spreadsheet' | 'csv' | 'json' | 'text' | 'other';

const ARTIFACT_FILE_KIND_KEYS: Record<ArtifactFileKind, string> = {
  spreadsheet: 'chat.taskCenter.artifact.fileType.spreadsheet',
  csv: 'chat.taskCenter.artifact.fileType.csv',
  json: 'chat.taskCenter.artifact.fileType.json',
  text: 'chat.taskCenter.artifact.fileType.text',
  other: 'chat.taskCenter.artifact.fileType.other'
};

function artifactFileKind(artifact: TaskArtifact): ArtifactFileKind {
  const media = artifact.media_type.toLowerCase();
  if (media.includes('spreadsheetml')) return 'spreadsheet';
  if (media.includes('csv')) return 'csv';
  if (media.includes('json')) return 'json';
  if (media.startsWith('text/')) return 'text';
  return 'other';
}

// 文件和收件目标都可能有多条回执。未知结果不能被其他成功回执覆盖，也不能暗示会重试。
export function deliverySummary(deliveries: readonly TaskArtifactDelivery[] = []) {
  if (deliveries.length === 0) return null;
  if (deliveries.some((item) => item.status === 'UNKNOWN')) {
    return { tone: 'unknown', key: 'chat.taskCenter.background.delivery.UNKNOWN' };
  }
  if (deliveries.some((item) => item.status === 'FAILED' && item.error_code === 'DELIVERY_ATTEMPTS_EXHAUSTED')) {
    return { tone: 'failed', key: 'chat.taskCenter.artifact.deliveryExhausted' };
  }
  if (deliveries.some((item) => item.status === 'FAILED')) {
    return { tone: 'failed', key: 'chat.taskCenter.artifact.deliveryFailed' };
  }
  if (deliveries.some((item) => item.status === 'DEGRADED')) {
    return { tone: 'partial', key: 'chat.taskCenter.artifact.partiallyDelivered' };
  }
  if (deliveries.every((item) => item.status === 'DELIVERED')) {
    return { tone: 'delivered', key: 'chat.taskCenter.artifact.delivered' };
  }
  return { tone: 'pending', key: 'chat.taskCenter.artifact.pending' };
}

/** 后台任务详情的紧凑文件网格：文件名/类型/大小/发送结果；版本与校验值只留在技术事实里。 */
export function CompactTaskArtifactGrid(props: TaskArtifactListProps) {
  const { t } = useTranslation();
  if (props.artifacts.length === 0) {
    return (
      <p className="chat-task-artifacts-empty" data-testid="chat-task-artifacts-empty">
        {t('chat.taskCenter.artifact.empty')}
      </p>
    );
  }
  return (
    <ul className="chat-task-artifact-grid" data-testid="chat-task-artifacts">
      {props.artifacts.map((artifact) => {
        const entry = props.state.entries[artifact.artifact_id] ?? IDLE_ARTIFACT_DOWNLOAD;
        const delivery = deliverySummary(artifact.deliveries);
        return (
          <li
            key={`${artifact.artifact_id}:${artifact.version}:${artifact.checksum}`}
            className="chat-task-artifact-card"
            data-testid="chat-task-artifact"
            data-artifact-id={artifact.artifact_id}
            data-artifact-version={artifact.version}
            data-artifact-checksum={artifact.checksum}
            data-download-phase={entry.phase}
          >
            <span className="chat-task-artifact-card-kind">
              {t(ARTIFACT_FILE_KIND_KEYS[artifactFileKind(artifact)])}
            </span>
            <div className="chat-task-artifact-card-main">
              <strong title={artifact.name}>{artifact.name}</strong>
              <span className="chat-task-artifact-card-meta">
                {t(ARTIFACT_FILE_KIND_KEYS[artifactFileKind(artifact)])} ·{' '}
                {formatBytes(artifact.size)}
                {delivery === null ? null : (
                  <span
                    className={`chat-task-artifact-card-delivery is-${delivery.tone}`}
                    data-testid="chat-task-artifact-delivery"
                  >
                    {t(delivery.key)}
                  </span>
                )}
              </span>
            </div>
            <Button
              size="small"
              theme="borderless"
              data-testid="chat-task-artifact-download"
              aria-label={t('chat.taskCenter.artifact.download', { name: artifact.name })}
              loading={entry.phase === 'DOWNLOADING'}
              onClick={() => props.onDownload(artifact)}
            >
              {entry.phase === 'DOWNLOADING'
                ? t('chat.taskCenter.artifact.downloading')
                : t('chat.taskCenter.artifact.downloadShort')}
            </Button>
            {entry.phase === 'SAVED' ? (
              <span className="chat-task-artifact-saved" data-testid="chat-task-artifact-saved">
                {t('chat.taskCenter.artifact.saved')}
              </span>
            ) : null}
            {entry.phase === 'FAILED' ? (
              <span
                className="chat-task-artifact-error"
                data-testid="chat-task-artifact-error"
                role="alert"
              >
                {t(artifactErrorKey(entry.errorCode))}
                {artifactErrorNeedsCode(entry.errorCode)
                  ? t('chat.taskCenter.error.codeSuffix', { code: entry.errorCode })
                  : null}
              </span>
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}
