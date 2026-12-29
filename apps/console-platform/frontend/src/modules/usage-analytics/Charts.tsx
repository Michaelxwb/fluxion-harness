import { useTranslation } from 'react-i18next';
import type { TooltipComponentFormatterCallbackParams } from 'echarts';
import { OverviewChart } from '../overview-dashboard/components/OverviewChart';
import type { Summary } from './services/usage';
import { useChartTheme } from '../overview-dashboard/hooks/useChartTheme';
import { bandRange, compactNumberText, formatHourRange, numberText, total, trendInput, type Controls } from './state';

function trendTooltip(params: TooltipComponentFormatterCallbackParams) {
  const entries = Array.isArray(params) ? params : [params];
  const values = entries.flatMap(({ value, marker, seriesName }) => typeof value === 'number'
    ? [`${marker ?? ''}${seriesName}  ${numberText(value)}`] : []);
  return values.length ? [entries[0].name, ...values].join('\n') : '';
}

export function Trend({ data }: { data: Summary }) {
  const { t, i18n } = useTranslation();
  const { colors } = useChartTheme();
  const showYear = data.start.slice(0, 4) !== data.end.slice(0, 4);
  const singleDay = data.start === data.end;
  const series = [
    { key: 'inputs', values: data.trend.map(trendInput), color: colors.primary },
    { key: 'cached', values: data.trend.map(row => row.cached ?? null), color: colors.success },
    { key: 'outputs', values: data.trend.map(row => row.outputs ?? null), color: colors.usageOutput }
  ].filter(item => item.values.some(value => value != null));
  return <section className="usage-trend">
    <h3>{t('usage.trend')}</h3>
    <div className="usage-plot"><OverviewChart option={{
      tooltip: { trigger: 'axis', renderMode: 'richText', formatter: trendTooltip },
      legend: { top: 0, right: 0, type: 'scroll', textStyle: { color: colors.text2 } },
      grid: { left: 4, right: 12, bottom: 2, top: 34, containLabel: true },
      xAxis: {
        type: 'category',
        axisLabel: { color: colors.text2 },
        data: data.trend.map(row => singleDay ? `${row.slot.slice(11, 13)}:00` : showYear ? row.slot : row.slot.slice(5))
      },
      yAxis: [
        { type: 'value', position: 'left', axisLabel: { color: colors.text2, formatter: (value: number) => compactNumberText(value, i18n.language) }, splitLine: { lineStyle: { color: colors.border, type: 'dashed' } } },
        { type: 'value', position: 'right', axisLabel: { color: colors.usageOutput, formatter: (value: number) => compactNumberText(value, i18n.language) }, splitLine: { show: false } }
      ],
      series: series.map(({key, values, color}) => ({
        name: t(`usage.${key}`), type: 'line', data: values, yAxisIndex: key === 'outputs' ? 1 : 0,
        itemStyle: { color }, areaStyle: { color, opacity: .10 }
      }))
    }} /></div>
  </section>;
}

export function Heat({ data, query, update }: Controls & { data: Summary }) {
  const { t } = useTranslation();
  const max = data.cells.reduce((peak, row) => Math.max(peak, row.known_total ?? 0), 1);
  const showYear = data.start.slice(0, 4) !== data.end.slice(0, 4);
  const slots = Array.from({ length: data.cells.length / 24 }, (_, i) =>
    data.cells.slice(i * 24, (i + 1) * 24)).reverse().flat();
  return <>
    <div className="usage-heat-legend"><small>{t('usage.low')}</small><i /><small>{t('usage.high')}</small></div>
    <div className="usage-heat-scroll"><div className="usage-hours">
      <div className="usage-hours-header">
        <span />{Array.from({length: 24}, (_, i) => <span key={i}>{i % 3 === 0 ? i : ''}</span>)}
      </div>
      {slots.map(row => {
        const selected = query.slot === row.slot;
        const known = row.inputs != null || row.outputs != null;
        const value = known ? total(row) : row.requests ? t('usage.unknown') : '0';
        const title = row.ranges.length
          ? [formatHourRange(row.slot, showYear), t('usage.run') + ' ' + row.requests, t('usage.total') + ' ' + value,
             ...row.ranges.map(range => range.join(' – '))].join('\n')
          : t('usage.missing');
        const alpha = known ? 0.16 + 0.84 * Math.sqrt((row.known_total ?? 0) / max) : 0.05;
        return <div key={row.slot} style={{display: 'contents'}}>
          {row.slot.endsWith(' 00') && <span>{row.slot.slice(showYear ? 0 : 5, 10)}</span>}
          <button title={title} aria-label={title} aria-pressed={selected} disabled={!row.ranges.length}
            style={{backgroundColor: `rgba(var(--usage-heat-rgb), ${alpha})`}}
            onClick={() => update({slot: selected ? undefined : row.slot, ...(query.dimension === 'run' ? {} : {dimension: 'run'})})}>
            {row.requests && !known ? '?' : ''}
          </button>
        </div>;
      })}
    </div></div>
  </>;
}

export function Bands({ data }: { data: Summary }) {
  const { t, i18n } = useTranslation();
  const max = Math.max(1, ...data.bands.map(band => band.requests));
  return <section>
    <h3 className="usage-section-heading"><span>{t('usage.bands')}</span><small>{t('usage.bandBasis')}</small></h3>
    <div className="usage-bands">{data.bands.map((band, i) => {
      return <div key={band.lower} className="usage-band-row">
        <span>{t(`usage.band${i}`)}<small>{bandRange(band.lower, data.bands[i + 1]?.lower)}</small></span>
        <span className="usage-bar" aria-hidden="true"><i style={{ width: band.requests / max * 100 + '%' }} /></span>
        <strong title={numberText(band.requests)}>{t('usage.bandCount', {
          count: band.requests,
          formattedCount: compactNumberText(band.requests, i18n.language)
        })}</strong>
      </div>;
    })}</div>
  </section>;
}
