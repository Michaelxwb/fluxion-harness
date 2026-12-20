import { Tag } from '@douyinfe/semi-ui';
import { useTranslation } from 'react-i18next';

import type { ExecutionResult } from './services/schedules';
import './taskDetail.css';

export function ExecutionResults({ result }: { result: ExecutionResult }) {
  const { t } = useTranslation();
  const business = result.result_status;
  const delivery = result.delivery_summary;
  const attention = business === 'blocked' || business === 'needs_attention';
  const inProgress = business === 'progress' && delivery == null;
  const status = delivery?.status ?? 'UNKNOWN';
  const deliveryLabel = (value: string) => t(`task.receipt.${value}`, t('task.receipt.UNKNOWN'));
  return (
    <div className="execution-results">
      <span>
        {t('task.business.label')}{' '}
        <Tag color={attention ? 'orange' : 'grey'}>
          {t(`task.business.${business ?? 'unknown'}`, t('task.business.unknown'))}
        </Tag>
      </span>
      {inProgress ? null : (
        <span>
          {t('task.receipt.label')}{' '}
          <Tag color={status === 'FAILED' ? 'red' : 'grey'}>{deliveryLabel(status)}</Tag>
        </span>
      )}
      {delivery?.intent_mismatch && <strong>{t('task.receipt.conflict')}</strong>}
      {delivery != null && (delivery.items ?? []).length > 0 && (
        <details>
          <summary>{t('task.receipt.targets')}</summary>
          {(delivery.items ?? []).map((item, index) => (
            <div key={`${item.target_label ?? 'target'}:${index}`} data-testid="task-receipt-target">
              <span>
                {item.target_label || t('task.receipt.target')} · {deliveryLabel(item.status)}
              </span>
              {(item.parts ?? []).length > 0 && (
                <ul>
                  {(item.parts ?? []).map((part) => (
                    <li key={`${part.kind}:${part.ordinal}`} data-testid="task-receipt-part">
                      {t(`task.receipt.part.${part.kind}`)} {part.ordinal + 1} ·{' '}
                      {deliveryLabel(part.status)}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          ))}
        </details>
      )}
    </div>
  );
}
