import { Button } from '@douyinfe/semi-ui';
import { IconClose } from '@douyinfe/semi-icons';
import { useTranslation } from 'react-i18next';
import { formatHourRange, type Controls } from './state';

export function ResultToolbar({ query, update, showYear }: Controls & { showYear: boolean }) {
  const { t } = useTranslation();
  return <div className="usage-result-toolbar">
    <div className="usage-tools">
      {(['run', 'user', 'agent'] as const).map(dimension =>
        <Button key={dimension} theme={query.dimension === dimension ? 'solid' : 'borderless'}
          aria-pressed={query.dimension === dimension} onClick={() => update({ dimension })}>
          {t(`usage.${dimension}`)}
        </Button>)}
    </div>
    {(query.group || query.slot) && <div className="usage-result-filters">
      {query.group && <span className="usage-active-filter">
        <span>{t(`usage.${query.group}`)} · {query.groupName ?? query.group_id}</span>
        <Button theme="borderless" size="small" icon={<IconClose />} aria-label={t('usage.back')}
          title={t('usage.back')} onClick={() => update({ dimension: query.group, page: query.groupPage })} />
      </span>}
      {query.slot && <span className="usage-active-filter">
        <span>{formatHourRange(query.slot, showYear)}</span>
        <Button theme="borderless" size="small" icon={<IconClose />} aria-label={t('usage.clearHour')}
          title={t('usage.clearHour')} onClick={() => update({ slot: undefined })} />
      </span>}
    </div>}
  </div>;
}
