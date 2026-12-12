/**
 * 审计列表表格供给（设计 §3.3 CMP-02「标准字段列，主展示字段打开详情」、§3.6 列表状态、§3.7 字段顺序）。
 *
 * 仓库级冻结 verifier 要求每个模块列表页（`*Page.tsx`）保留公共 `RemoteTable`（内置
 * `PaginationFooter`），因此本文件以「RemoteTable 入参工厂」形态供给：列定义（docs/15 口径）、
 * 行渲染（`StatusTag`/`DateTimeText`/`EntityLink`）、空态与错误态槽位、以及 page/pageSize/total 的
 * footer 联动，全部在这里产出，由 `AuditPage` 原样展开给 `RemoteTable`（不整表替换、不在页面重复套壳）。
 */

import { IconChevronRight, IconGlobe } from '@douyinfe/semi-icons';
import { Button } from '@douyinfe/semi-ui';
import type { TFunction } from 'i18next';

import { DateTimeText } from '../../../components/common/DateTimeText';

import { CopyButton } from '../../../components/common/CopyButton';
import { EmptyState } from '../../../components/common/EmptyState';
import { EntityLink } from '../../../components/common/EntityLink';
import {
  auditActionLabel,
  auditActorLabel,
  auditSourceLabel,
  auditStatusOptions,
  auditTargetLabel
} from '../auditLabels';
import { ErrorState } from '../../../components/common/ErrorState';
import type { RemoteTableProps } from '../../../components/common/RemoteTable';
import { StatusTag } from '../../../components/common/StatusTag';
import { TableText } from '../../../components/common/TableText';
import type { AuditListItem } from '../types';

/** 列表渲染入参：设计 §3.4 的 `AuditTableProps` + 列表状态机的失败/重试/清筛选出口。 */
export interface AuditTableOptions {
  items: AuditListItem[];
  loading: boolean;
  /** 服务端回显页码（`useAuditList` 以响应为准，见 hooks/useAuditList.ts）。 */
  page: number;
  pageSize: number;
  /** 服务端总数：footer 的区间文案与总页数都由它驱动。 */
  total: number;
  failed: boolean;
  onPageChange(page: number, pageSize: number): void;
  /** 主展示字段/Trace ID 打开审计详情的 seam（TASK-013 的详情 SideSheet 消费）。 */
  onOpenDetail(item: AuditListItem): void;
  onOpenEgress(item: AuditListItem): void;
  /** 关联对象「Run …」直达运行详情侧栏（与审计详情内的关联行为一致，不再重复打开审计详情）。 */
  onOpenRun(runId: string): void;
  /** Trace ID 下钻：查看该 Trace 下的全部审计记录（与运行详情是两个不同的落点）。 */
  onOpenTrace(traceId: string): void;
  /** 关联对象「Task …」落任务列表深链（同审计详情内「关联 Task」的既有口径）。 */
  onOpenTask(taskId: string): void;
  /** 失败态重试（[E-06] 保留筛选条件）。 */
  onRetry(): void;
  /** 空态「清筛选」出口（设计 §3.6）。 */
  onReset(): void;
  t: TFunction;
}

/** 列数组契约：与 `RemoteTableProps.columns` 同口径（去掉可选），拆出的列片段共用同一返回类型。 */
type AuditTableColumns = NonNullable<RemoteTableProps<AuditListItem>['columns']>;

/** Trace ID 为首列主展示字段；八字段的名称与口径见 docs/15 §2。 */
function buildAuditColumns(
  t: TFunction,
  onOpenDetail: (item: AuditListItem) => void,
  onOpenRun: (runId: string) => void,
  onOpenTask: (taskId: string) => void,
  onOpenTrace: (traceId: string) => void,
  onOpenEgress: (item: AuditListItem) => void
): AuditTableColumns {
  return [
    buildTraceColumn(t, (item) => item.egressCount ? onOpenEgress(item) : onOpenDetail(item), onOpenRun, onOpenTrace),
    ...buildIdentityColumns(t),
    ...buildTargetColumns(t, onOpenDetail, onOpenRun, onOpenTask, onOpenEgress),
    ...buildResultColumns(t)
  ];
}

/**
 * Trace 可关联多条记录，两个入口分工：
 * - RUN 行（操作行没有单条审计详情）→ 下钻该 Trace 的全部审计记录；
 * - 事件行 → 按当前 auditId 打开审计详情；无 Trace 时明确展示审计 ID。
 */
function buildTraceColumn(
  t: TFunction,
  onOpenDetail: (item: AuditListItem) => void,
  onOpenRun: (runId: string) => void,
  onOpenTrace: (traceId: string) => void
): AuditTableColumns[number] {
  return {
    title: t('audit.columns.traceOrAudit'),
    dataIndex: 'traceId',
    width: 'auto',
    ellipsis: true,
    render: (traceId: string | undefined, record: AuditListItem) => {
      if (record.auditType === 'RUN' && record.taskId && !record.traceId) return '—';
      const value = traceId || record.auditId;
      const display = traceId || `${t('audit.detail.field.auditId')} ${record.auditId}`;
      const open =
        record.auditType === 'RUN'
          ? record.traceId
            ? () => onOpenTrace(record.traceId as string)
            : () => record.runId && onOpenRun(record.runId)
          : () => onOpenDetail(record);
      const openTitle =
        record.auditType === 'RUN'
          ? t('audit.trace.openRecords')
          : record.traceId ?? record.auditId;
      return (
        <span className="copyable-text" title={openTitle}>
          <EntityLink testId={`audit-trace-${record.auditId}`} onClick={open}>
            <TableText>
              {record.traceId ? display : t('audit.trace.auditOnly', { id: shortId(record.auditId) })}
            </TableText>
          </EntityLink>
          <CopyButton value={value} />
        </span>
      );
    }
  };
}

/** 时间 / 审计类型 / 操作用户 / Agent：身份与归类字段。 */
function buildIdentityColumns(t: TFunction): AuditTableColumns {
  return [
    {
      title: t('audit.columns.time'),
      dataIndex: 'occurredAt',
      width: 176,
      // 与其它列表一致：统一使用共享 DateTimeText（不另做层级样式）
      render: (value: string) => <DateTimeText value={value} />
    },
    {
      title: t('audit.columns.auditType'),
      dataIndex: 'auditType',
      // en-US “Config change” + 色点 + 单元格内边距在 110px 下会裁切，按最长文案留足。
      width: 136,
      render: (value: AuditListItem['auditType']) => (
        <span className="audit-type">
          <span className="audit-type-dot" data-kind={value} />
          {t(`audit.auditType.${value}`)}
        </span>
      )
    },
    {
      title: t('audit.columns.actor'),
      dataIndex: 'actorName',
      width: 104,
      ellipsis: true,
      render: (_: unknown, record: AuditListItem) => (
        <TableText>{auditActorLabel(t, record)}</TableText>
      )
    },
    {
      title: t('audit.columns.agent'),
      dataIndex: 'agentId',
      width: 112,
      ellipsis: true,
      render: (_: unknown, record: AuditListItem) => <TableText>{record.agentName ?? record.agentId ?? '-'}</TableText>
    }
  ];
}

/** 关联对象 ID 在列表取前 8 位；详情提供完整标识。 */
function shortId(value: string): string {
  return value.slice(0, 8);
}

/**
 * 关联对象 / 动作（设计 §3.3.1）：`Run <短id>` / `Task <短id>` 直达对应实体详情——Run 就地
 * 打开运行详情、Task 落任务列表深链（与审计详情内的关联链接同一口径）；CONFIG 行的
 * `资源类型/短id` 仍打开本行审计详情。这样列表的两个入口不再重复打开同一个弹窗。
 */
function buildTargetColumns(
  t: TFunction,
  onOpenDetail: (item: AuditListItem) => void,
  onOpenRun: (runId: string) => void,
  onOpenTask: (taskId: string) => void,
  onOpenEgress: (item: AuditListItem) => void
): AuditTableColumns {
  return [
    {
      // 关联对象：Run 优先、其次 Task；CONFIG 行回落资源类型/短 id；
      // 运行类行两个外键都为空时显示 `-`，不编造内容。
      title: t('audit.columns.related'),
      dataIndex: 'runId',
      width: 'auto',
      ellipsis: true,
      render: (_: unknown, record: AuditListItem) =>
        renderAuditTarget(t, record, onOpenDetail, onOpenRun, onOpenTask)
    },
    {
      title: t('audit.columns.action'),
      dataIndex: 'action',
      width: 'auto',
      ellipsis: true,
      render: (_: unknown, record: AuditListItem) => renderAuditAction(t, record, onOpenEgress)
    }
  ];
}

function AuditSourceTag({ label }: { label: string }) {
  if (!label) return null;
  return (
    <span style={{
      flex: 'none', padding: '0 5px', border: '1px solid var(--semi-color-border)',
      borderRadius: 4, color: 'var(--semi-color-text-2)', fontSize: 11, lineHeight: '16px'
    }}>
      {label}
    </span>
  );
}

function renderAuditTarget(
  t: TFunction,
  record: AuditListItem,
  onOpenDetail: (item: AuditListItem) => void,
  onOpenRun: (runId: string) => void,
  onOpenTask: (taskId: string) => void
) {
  const runId = record.runId;
  if (runId) return renderRunTarget(t, record, runId, onOpenRun);
  const taskId = record.taskId;
  if (taskId) {
    return (
      <span className="audit-target">
        <span className="audit-target-link">
          <EntityLink testId={`audit-link-${record.auditId}`} onClick={() => onOpenTask(taskId)}>
            <TableText>{t('audit.target.task', { id: shortId(taskId) })}</TableText>
          </EntityLink>
        </span>
        {record.auditType === 'RUN' && <CopyButton value={taskId} />}
        <AuditSourceTag label={t('audit.source.BACKGROUND_TASK')} />
      </span>
    );
  }
  if (record.auditType === 'CONFIG') {
    return (
      <EntityLink testId={`audit-link-${record.auditId}`} onClick={() => onOpenDetail(record)}>
        <TableText>{auditTargetLabel(t, record.target)}</TableText>
      </EntityLink>
    );
  }
  return '-';
}

function renderRunTarget(
  t: TFunction, record: AuditListItem, runId: string, onOpenRun: (runId: string) => void
) {
  const source = record.auditType === 'RUN' ? auditSourceLabel(t, record.action) : '';
  return (
    <span className="audit-target">
      {/* 链接可收缩、来源标签不收缩，窄列优先省略短 ID。 */}
      <span className="audit-target-link">
        <EntityLink testId={`audit-link-${record.auditId}`} onClick={() => onOpenRun(runId)}>
          <span className="table-text" title={t('audit.target.run', { id: shortId(runId) })}>
            {t('audit.target.runPrefix')}{' '}
            <span className="audit-object-id">{shortId(runId)}</span>
          </span>
        </EntityLink>
      </span>
      <AuditSourceTag label={source} />
    </span>
  );
}

function renderAuditAction(t: TFunction, record: AuditListItem, onOpenEgress: (item: AuditListItem) => void) {
  const action = record.auditType === 'RUN'
    ? record.summary || (record.taskId ? t('audit.action.backgroundTaskRun') : auditActionLabel(t, record))
    : auditActionLabel(t, record);
  if (!record.egressCount) return <TableText>{action}</TableText>;
  const testId = `audit-egress-${record.auditId}`;
  if (record.auditType !== 'RUN') {
    return (
      <EntityLink testId={testId} onClick={() => onOpenEgress(record)}>
        {t('audit.egress.calls', { count: record.egressCount })}
      </EntityLink>
    );
  }
  return (
    <div className="audit-run-action">
      <TableText>{action}</TableText>
      <Button size="small" type="tertiary" theme="light" className="audit-run-egress"
        data-testid={testId} onClick={() => onOpenEgress(record)}>
        <span className="audit-run-egress-content">
          <IconGlobe size="small" aria-hidden="true" />
          <span>{t('audit.egress.runCalls', { count: record.egressCount })}</span>
          {!!record.egressBlockedCount && (
            <span className="audit-run-egress-blocked">{t('audit.egress.blockedCount', { count: record.egressBlockedCount })}</span>
          )}
          <IconChevronRight size="small" aria-hidden="true" />
        </span>
      </Button>
    </div>
  );
}

/** 执行结果列复用 `StatusTag`。 */
function buildResultColumns(t: TFunction): AuditTableColumns {
  const statusOptions = auditStatusOptions(t);

  return [
    {
      title: t('audit.columns.result'),
      dataIndex: 'resultStatus',
      width: 84,
      render: (value: string) => <StatusTag status={value} options={statusOptions} />
    }
  ];
}

/** 供给 `RemoteTable` 的完整入参：列/行渲染、空态与错误态槽位、分页联动（footer 反映服务端 total）。 */
export function buildAuditTableProps(
  options: AuditTableOptions
): RemoteTableProps<AuditListItem> {
  const { t } = options;
  return {
    className: 'audit-table app-table-fit app-table-nowrap',
    scroll: { x: '100%' },
    rowKey: 'auditId',
    onRow: (record?: AuditListItem) =>
      record && record.auditType === 'RUN' && record.resultStatus === 'FAILED'
        ? { className: 'audit-row-failed' }
        : {},
    loading: options.loading,
    columns: buildAuditColumns(
      t,
      options.onOpenDetail,
      options.onOpenRun,
      options.onOpenTask,
      options.onOpenTrace,
      options.onOpenEgress
    ),
    dataSource: options.items,
    page: options.page,
    pageSize: options.pageSize,
    total: options.total,
    onPageChange: (page) => options.onPageChange(page, options.pageSize),
    onPageSizeChange: (pageSize) => options.onPageChange(1, pageSize),
    empty: options.failed ? (
      <ErrorState onRetry={options.onRetry} />
    ) : (
      // 设计 §3.6：空态提供「清筛选」出口。
      <EmptyState
        title={t('common.empty')}
        description={t('common.emptyHint')}
        action={<Button onClick={options.onReset}>{t('common.reset')}</Button>}
      />
    )
  };
}
