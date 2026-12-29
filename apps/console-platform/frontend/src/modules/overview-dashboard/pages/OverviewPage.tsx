import { Banner, Button, Tabs } from '@douyinfe/semi-ui';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSearchParams } from 'react-router-dom';
import { PageHeader, PageSection } from '../../../components/common/ConsolePage';
import { ErrorState } from '../../../components/common/ErrorState';
import { AttentionSummary } from '../components/AttentionSummary';
import { KpiCards, OverviewSkeleton } from '../components/KpiCards';
import { OverviewCharts } from '../components/OverviewCharts';
import { OverviewToolbar } from '../components/OverviewToolbar';
import { ResourceSummary } from '../components/ResourceSummary';
import { useOverview } from '../hooks/useOverview';
import type { OverviewData } from '../types';
import UsageDashboard from '../../usage-analytics/UsageDashboard';
import { UsageToolbar } from '../../usage-analytics/UsageToolbar';
import { useUsageDashboard } from '../../usage-analytics/useUsageDashboard';

function OverviewContent({ data }: { data: OverviewData }) {
  return (
    <div className="overview-body">
      <div className="overview-status">
        <PageSection>
          <div className="overview-status-grid">
            <ResourceSummary resources={data.resources} />
            <AttentionSummary data={data} />
          </div>
        </PageSection>
      </div>
      <KpiCards kpis={data.kpis} />
      <OverviewCharts data={data} />
    </div>
  );
}

export function OverviewPage() {
  const { t } = useTranslation();
  const [days, setDays] = useState(7);
  const [searchParams, setSearchParams] = useSearchParams();
  const overview = useOverview(days);
  const activeTab = searchParams.get('tab') === 'usage' ? 'usage' : 'overview';
  const usage = useUsageDashboard(activeTab === 'usage');
  const selectTab = (key: string) => {
    const next = new URLSearchParams(searchParams);
    if (key === 'overview') next.delete('tab');
    else next.set('tab', key);
    setSearchParams(next, { replace: true });
  };
  const firstLoadFailed = overview.error && overview.data === null;
  return (
    <div className="overview-dashboard" data-testid="overview-dashboard">
      <PageHeader
        title={t('overview.title')}
        description={t('overview.subtitle')}
        extra={activeTab === 'overview' ? <OverviewToolbar
              days={days}
              onDaysChange={setDays}
              loading={overview.loading}
              data={overview.data}
              onRefresh={overview.reload}
            /> : null}
      />
      <Tabs className="overview-view-tabs" type="line" activeKey={activeTab} onChange={selectTab}
        tabBarClassName={activeTab === 'usage' ? 'overview-usage-tab-bar' : undefined}
        tabBarExtraContent={activeTab === 'usage' ? (
          <UsageToolbar scope={usage.scope} bands={usage.summary.data?.bands ?? []} onApply={usage.apply} />
        ) : null}
      >
        <Tabs.TabPane itemKey="overview" tab={t('overview.tabs.overview')}>
      {overview.error && overview.data !== null ? (
        <Banner
          type="warning"
          data-testid="overview-refresh-error"
          description={
            <>
              {t('overview.refreshFailed')}{' '}
              <Button
                type="primary"
                theme="borderless"
                data-testid="overview-refresh-retry"
                onClick={overview.reload}
              >
                {t('common.retry')}
              </Button>
            </>
          }
        />
      ) : null}
      {firstLoadFailed ? (
        <PageSection>
          <ErrorState description={t('overview.loadFailed')} onRetry={overview.reload} />
        </PageSection>
      ) : overview.data === null ? (
        <PageSection>
          <OverviewSkeleton />
        </PageSection>
      ) : (
        <OverviewContent data={overview.data} />
      )}
        </Tabs.TabPane>
        <Tabs.TabPane itemKey="usage" tab={t('overview.tabs.usage')}>
          <UsageDashboard scope={usage.scope} summary={usage.summary} query={usage.query} update={usage.update}
            active={activeTab === 'usage'} />
        </Tabs.TabPane>
      </Tabs>
    </div>
  );
}
