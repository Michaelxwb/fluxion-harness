import { useTranslation } from 'react-i18next';

import { CopyButton } from '../../../components/common/CopyButton';
import type { ExecutionDetail } from '../types';
import { taskFailureReason } from './taskResult';

export function ExecutionFailure({ detail }: { detail: ExecutionDetail }) {
  const { t } = useTranslation();
  const message = detail.error_message;
  return (
    <div className="chat-background-error" data-testid="chat-background-error">
      <p className="chat-background-error-summary" data-testid="chat-background-error-summary" role="alert">
        {taskFailureReason(t, detail.error_code, true)}
      </p>
      {message?.trim() && (
        <details
          key={detail.execution_id}
          className="chat-background-error-details"
          data-testid="chat-background-error-full"
        >
          <summary>{t('chat.taskCenter.background.result.showFullError')}</summary>
          <pre className="chat-background-error-text" data-testid="chat-background-error-text">{message}</pre>
          <div className="chat-background-error-actions">
            <CopyButton
              value={message}
              label={t('chat.taskCenter.background.result.copyError')}
              testId="chat-background-error-copy"
            />
            <span className="chat-background-error-hint">
              {t('chat.taskCenter.background.result.redactedHint')}
            </span>
          </div>
        </details>
      )}
    </div>
  );
}
