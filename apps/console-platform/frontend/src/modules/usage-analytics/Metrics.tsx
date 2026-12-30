import { IconLayers, IconPulse, IconPieChartStroked } from '@douyinfe/semi-icons';
import { useTranslation } from 'react-i18next';
import type { Summary } from './services/usage';
import { metrics, numberText, rate } from './state';

export function Metrics({ data }: { data: Summary }) {
  const { t } = useTranslation();
  const usage = metrics(data.trend);
  const partial = usage.partial ? ' *' : '';
  const cacheNote = t('usage.cacheRateDetail', {
    inputs: numberText(usage.inputs),
    cached: numberText(usage.cached)
  });
  const items = [
    { key: 'total', icon: <IconLayers aria-hidden />, value: numberText(usage.known_total) + partial,
      note: `${t('usage.inputs')} ${numberText(usage.inputs)} · ${t('usage.outputs')} ${numberText(usage.outputs)}` },
    { key: 'requests', icon: <IconPulse aria-hidden />, value: numberText(usage.requests), note: data.start === data.end ? data.start : `${data.start} – ${data.end}` },
    { key: 'rate', icon: <IconPieChartStroked aria-hidden />, value: rate(usage, usage.inputs), note: cacheNote }
  ];
  return <div className="usage-kpis">{items.map(item =>
    <section key={item.key}>
      <span>{item.icon}{t(`usage.${item.key}`)}</span>
      <strong>{item.value}</strong>
      {item.note && (item.key === 'rate'
        ? <small className="usage-cache-note" title={item.note}>{item.note}</small>
        : <small>{item.note}</small>)}
    </section>)}</div>;
}
