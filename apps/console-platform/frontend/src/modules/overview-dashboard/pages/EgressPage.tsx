import { Banner, Button } from '@douyinfe/semi-ui';
import { useTranslation } from 'react-i18next';
import { ErrorState } from '../../../components/common/ErrorState';
import { PageSection } from '../../../components/common/ConsolePage';
import { EgressSummary } from '../components/EgressSummary';
import { OverviewSkeleton } from '../components/KpiCards';
import { OverviewToolbar } from '../components/OverviewToolbar';
import { useEgressTargets } from '../hooks/useEgressTargets';

export function EgressMonitor() {
  const { t } = useTranslation();
  const targets = useEgressTargets();
  const { query, change, data, failed, loading, reload } = targets;
  return (
    <div className="overview-dashboard egress-monitoring-page" data-testid="egress-monitoring-page">
      <OverviewToolbar days={query.days} onDaysChange={(days) => { if (days !== query.days) change({ days, page: 1 }); }}
        loading={loading} data={data} onRefresh={reload} />
      {failed && data ? (
        <Banner type="warning" description={<>{t('overview.refreshFailed')}{' '}
          <Button type="primary" theme="borderless" onClick={reload}>{t('common.retry')}</Button>
        </>} />
      ) : null}
      {data ? (
        <EgressSummary egress={data} items={targets.items} loading={loading} page={query.page} pageSize={query.pageSize}
          onPageChange={(page) => change({ page })}
          onPageSizeChange={(pageSize) => { if (pageSize !== query.pageSize) change({ page: 1, pageSize }); }} />
      ) : failed ? (
        <PageSection><ErrorState description={t('overview.loadFailed')} onRetry={reload} /></PageSection>
      ) : (
        <PageSection><OverviewSkeleton /></PageSection>
      )}
    </div>
  );
}
