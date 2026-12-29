import { Button } from '@douyinfe/semi-ui';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { DateRangeFilter } from '../../components/common/DateRangeFilter';
import { customWindow, pickerDates, type Window } from './state';

export function Period({ value, onChange }: {
  value: Window;
  onChange(value: Window): void;
}) {
  const { t } = useTranslation();
  const [dates, setDates] = useState<Date[]>(() => pickerDates(value.start ? value : undefined));
  const [invalid, setInvalid] = useState(false);
  return <div className="usage-period-wrap">
    <div className="usage-period" role="group" aria-label={t('overview.range.label')}>
      {([1, 7, 30] as const).map(days => <Button key={days} size="small" htmlType="button"
        theme={value.days === days ? 'solid' : 'borderless'} aria-pressed={value.days === days}
        data-testid={`usage-period-${days}`}
        onClick={() => { setDates([]); setInvalid(false); onChange({ days }); }}>
        {t(days === 1 ? 'overview.range.today' : days === 7 ? 'overview.range.week' : 'overview.range.month')}
      </Button>)}
      <DateRangeFilter testId="usage-period-dates" label={t('usage.period')} value={dates} onChange={range => {
        setDates(range);
        const custom = customWindow(range);
        setInvalid(range.length === 2 && !custom);
        if (custom) onChange(custom);
        else if (!range.length) onChange({ days: 1 });
      }} />
    </div>
    {invalid && <small role="alert">{t('usage.rangeError')}</small>}
  </div>;
}
