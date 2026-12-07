import { Tag } from '@douyinfe/semi-ui';
import { useTranslation } from 'react-i18next';
import { PageSection } from '../../../components/common/ConsolePage';
import { RemoteTable, type RemoteTableProps } from '../../../components/common/RemoteTable';
import { formatNumber } from '../formatters';
import type { EgressTargets } from '../services/egressTargets';

type Target = EgressTargets['items'][number];
type Props = Pick<RemoteTableProps<Target>, 'loading' | 'page' | 'pageSize' | 'onPageChange' | 'onPageSizeChange'> & {
  egress: EgressTargets;
  items: Target[];
};
const PAGE_SIZES = [10, 20, 50, 100];

export function EgressSummary({ egress, items, ...pagination }: Props) {
  const { t, i18n } = useTranslation();
  const columns: RemoteTableProps<Target>['columns'] = [
    { title: t('overview.egress.platform'), dataIndex: 'platformName', width: 145,
      render: (value: string | null) => value ?? '—' },
    { title: t('overview.egress.method'), dataIndex: 'method', width: 105 },
    { title: t('overview.egress.target'), dataIndex: 'url' },
    { title: t('overview.egress.count'), dataIndex: 'requestCount', width: 90 },
    { title: t('overview.egress.blocked'), dataIndex: 'blockedCount', width: 100,
      render: (value: number) => value > 0 ? <Tag color="red">{value}</Tag> : value }
  ];
  return <PageSection title={t('overview.egress.title')}>
    <div className="overview-egress-kpis">
      <span>{t('overview.egress.requests')}: <strong>{formatNumber(egress.requestCount, i18n.language)}</strong></span>
      <span>{t('overview.egress.sent')}: <strong>{formatNumber(egress.sentCount, i18n.language)}</strong></span>
      <span>{t('overview.egress.completed')}: <strong>{formatNumber(egress.completedCount, i18n.language)}</strong></span>
      <span>{t('overview.egress.failed')}: <strong>{formatNumber(egress.failedCount, i18n.language)}</strong></span>
      <span>{t('overview.egress.blocked')}: <strong className="overview-egress-danger">{formatNumber(egress.blockedCount, i18n.language)}</strong></span>
      <span>{t('overview.egress.averageLatency')}: <strong>{egress.averageLatencyMs === null ? '—' : `${Math.round(egress.averageLatencyMs)} ms`}</strong></span>
    </div>
    <RemoteTable<Target> {...pagination} rowKey="key" columns={columns} dataSource={items}
      total={egress.total} pageSizeOptions={PAGE_SIZES} empty={t('overview.egress.empty')} />
  </PageSection>;
}
