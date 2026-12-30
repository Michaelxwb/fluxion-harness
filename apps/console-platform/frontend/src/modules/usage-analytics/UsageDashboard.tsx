import { RelatedDetailController, useRelatedDetail } from '../run-observability/RelatedDetailController';
import { Button, Spin } from '@douyinfe/semi-ui';
import { useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { DateTimeText } from '../../components/common/DateTimeText';
import { EntityLink } from '../../components/common/EntityLink';
import { PaginationFooter } from '../../components/common/PaginationFooter';
import { Bands, Heat, Trend } from './Charts';
import { Metrics } from './Metrics';
import { ResultToolbar } from './ResultToolbar';
import { readResults, type Summary } from './services/usage';
import { numberText, pageSizes, rate, total, type Controls, type UsageScope } from './state';
import { useUsageData, type UsageLoad } from './useUsageDashboard';
import './usage.css';

type ResultsData = Awaited<ReturnType<typeof readResults>>;

function Results({ query, update, results }: Controls & { results: ResultsData }) {
  const { t } = useTranslation();
  const related = useRelatedDetail();
  const grouping = results.dimension === 'run' ? undefined : results.dimension;
  return <>
    <div className="usage-scroll"><table><thead><tr>
      {(grouping ? [grouping, 'run'] : ['time', 'runObjectHeader', 'user', 'agent'])
        .map(key => <th key={key}>{t(`usage.${key}`)}</th>)}
      {!grouping && <th>Trace ID</th>}
      {['inputs','cached','rate','outputs','total'].map(key => <th key={key}>{t(`usage.${key}`)}</th>)}
    </tr></thead><tbody>{results.items.map(row =>
      <tr key={'run_id' in row ? row.run_id : row.group_id}>
        {'run_id' in row ? <>
          <td><DateTimeText value={row.create_time} /></td><td><div className="usage-run-object">
            <EntityLink testId={`usage-run-${row.run_id}`} onClick={() => related.openRun(row.run_id)}>
              <span>{t('usage.runObject', { id: row.run_id.slice(0, 8) })}</span>
            </EntityLink>
            <small>{t(`usage.channel.${row.channel_type ?? 'WEBCHAT'}`, { defaultValue: row.channel_type ?? 'WEBCHAT' })}</small>
          </div></td><td>{row.user_name}</td><td>{row.agent_name}</td>
          <td><Button theme="borderless"
            onClick={() => related.openRun(row.run_id)}>{row.trace_id || row.run_id}</Button></td>
        </> : <>
          <td><Button theme="borderless" onClick={() => update({dimension:'run', group:grouping,
            group_id:row.group_id, groupName:row.name, groupPage:query.page})}>{row.name}</Button></td><td>{row.requests}</td>
        </>}
        <td>{numberText(row.inputs)}{row.missing_input ? ' *' : ''}</td><td>{numberText(row.cached)}</td>
        <td title={t('usage.covered') + ' ' + numberText(row.covered) + '/' + numberText(row.inputs)}>{rate(row)}</td>
        <td>{numberText(row.outputs)}</td><td>{total(row)}</td>
      </tr>)}</tbody></table></div>
    {!results.total && <div className="usage-empty"><strong>{t('usage.empty')}</strong><small>{t('usage.emptyHint')}</small></div>}
    {results.items.some(row => row.missing_input || row.missing_output) && <small>* {t('usage.partial')}</small>}
    <RelatedDetailController state={related.state} onClose={related.close}
      onOpenRun={related.openRun} onOpenTask={related.openTask} />
    <PaginationFooter total={results.total} page={results.page} pageSize={results.page_size} pageSizeOptions={pageSizes}
      onPageChange={page => update({page})}
      onPageSizeChange={value => {
        const pageSize = pageSizes.find(size => size === value);
        if (pageSize) update({ pageSize });
      }} />
  </>;
}

function Loading({ state, children }: {
  state: { failed?: boolean; loading: boolean; retry(): void };
  children: React.ReactNode;
}) {
  const { t } = useTranslation();
  return state.failed ? <Button onClick={state.retry}>{t('usage.failed')}</Button>
    : <Spin spinning={state.loading}>{children}</Spin>;
}

export default function UsageDashboard({ scope, query, update, summary, active }: Controls & {
  scope: UsageScope;
  summary: UsageLoad<Summary>;
  active: boolean;
}) {
  const { t } = useTranslation();
  const results = useUsageData(useCallback(signal => readResults(query, scope, signal), [query, scope]), active);
  const showYear = summary.data?.start.slice(0, 4) !== summary.data?.end.slice(0, 4);
  return <div className="usage-page">
    <Loading state={summary}>{summary.data && <>
      <Metrics data={summary.data} />
      <div className="usage-chart-row">
        <Trend data={summary.data} />
        <Bands data={summary.data} />
      </div>
      <section className="usage-heat">
        <header className="usage-header">
          <h3>{t('usage.heat')} <small>{summary.data.timezone}</small></h3>
          <small>{summary.data.start} – {summary.data.end}</small>
        </header>
        {summary.data.sparse_days && <small>{t('usage.activeDaysOnly')}</small>}
        <Heat data={summary.data} query={query} update={update} />
      </section>
    </>}</Loading>
    <section>
      <ResultToolbar query={query} update={update} showYear={showYear} />
      <Loading state={results}>{results.data && <Results query={query} update={update} results={results.data} />}</Loading>
    </section>
  </div>;
}
