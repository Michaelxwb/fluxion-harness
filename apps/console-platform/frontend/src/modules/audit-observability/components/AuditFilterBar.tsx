/**
 * 审计列表筛选栏（设计 §3.3 CMP-04 / §3.3.1）。
 *
 * 受控展示组件：`value` 由 `AuditPage` 持有，本组件只上抛筛选补丁，不直接调 service。
 * 所有变更统一经 `emit` 出口，把 `page` 重置为 1（设计 §3.4）；`undefined` 表示清空该筛选项
 * （service 层会丢弃未设置项，不会污染查询串）。后端 snake_case 只出现在 service 层。
 *
 * 关键字文本是**例外**：输入期间只改本地草稿（`keywordDraft`），**回车或刷新**时经 `emit` 提交 ——
 * 否则每敲一键都会触发一次查询。下拉/日期保持选中即生效。
 */

import { useEffect, useState } from 'react';
import { Input, Select } from '@douyinfe/semi-ui';
import { useTranslation } from 'react-i18next';

import { DateRangeFilter } from '../../../components/common/DateRangeFilter';
import { ListActionButton } from '../../../components/common/ListActionButton';
import type { AuditFilterOptions, AuditListQuery } from '../types';

export interface AuditFilterBarProps {
  value: AuditListQuery;
  options?: AuditFilterOptions;
  onChange(patch: Partial<AuditListQuery>): void;
  /** 清空全部筛选并回到第 1 页（设计 §3.3.1「重置」）。 */
  onReset(): void;
  /** 按当前筛选重取当前页（设计 §3.3.1「刷新」）。 */
  onRefresh(): void;
}

const AUDIT_TYPES = ['RUN', 'CONFIG', 'TOOL', 'EGRESS', 'MODEL'] as const;

/**
 * 资源类型翻译登记，含历史别名。可选项由后端当前范围的实际数据决定。
 */
export const RESOURCE_TYPES = [
  'RUN',
  'TASK',
  'AGENT',
  'AGENT_ACCESS_GRANT',
  'AGENT_SKILL_BINDING',
  'BIND_CODE',
  'CHANNEL_IDENTITY',
  'CHAT_ACCESS_TOKEN',
  'CONSOLE_ACCOUNT',
  'HTTP',
  'MCP',
  'LEARNING_FAMILY',
  'MCP_SERVER',
  'MEMORY_EXPERIENCE',
  'MODEL',
  'MODEL_CREDENTIAL',
  'MODEL_DEPLOYMENT',
  'MODEL_QUOTA_GROUP',
  'PLATFORM_SETTING',
  'PLATFORM_USER',
  'SKILL',
  'SKILL_ARTIFACT',
  'SKILL_DRAFT',
  'SKILL_USER_GRANT',
  'TOOL',
  'USER_MEMORY',
  'project_platform',
  'shared_credential_ref',
  'user_credential_ref',
  'PROJECT_PLATFORM',
  'USER',
  'GRANT'
] as const;

/** 执行结果域取后端 `audit_query_service.RESULT_STATUSES`（Console 归一口径）：含策略拒绝。 */
const RESULT_STATUSES = ['SUCCESS', 'FAILED', 'DENIED', 'BLOCKED', 'RUNNING', 'CANCELLED', 'QUEUED', 'WAITING_EXTERNAL', 'WAITING_HUMAN'] as const;
const RESOURCE_TYPE_LABELS: ReadonlySet<string> = new Set(RESOURCE_TYPES);
const RESULT_STATUS_LABELS: ReadonlySet<string> = new Set(RESULT_STATUSES);

function withSelection(options: readonly string[] = [], selected?: string): string[] {
  return selected && !options.includes(selected) ? [...options, selected] : [...options];
}

function toIsoStart(value: Date | null | undefined): string | undefined {
  if (!value) return undefined;
  const start = new Date(value);
  start.setHours(0, 0, 0, 0);
  return start.toISOString();
}

/** 审计闭区间按本地日历取次日零点前一微秒。Date 只到毫秒，补齐 PostgreSQL 的剩余三位。 */
function toIsoEndOfDay(value: Date | null | undefined): string | undefined {
  if (!value) return undefined;
  const next = new Date(value);
  next.setHours(24, 0, 0, 0);
  return new Date(next.getTime() - 1).toISOString().replace('Z', '999Z');
}

export function AuditFilterBar(props: AuditFilterBarProps) {
  const { t } = useTranslation();
  const { value } = props;
  const resources = withSelection(props.options?.resourceTypes, value.resourceType);
  const statuses = withSelection(props.options?.resultStatuses, value.resultStatus);

  /** 关键字草稿：输入期间不查询，回车或刷新时经 `emit` 提交。 */
  const [keywordDraft, setKeywordDraft] = useState(value.keyword ?? '');

  // 仅在「已生效的 keyword」变化时回填草稿（回车提交、重置清空）。
  // 依赖只能写 value.keyword：写成 value 会让选任意下拉都冲掉正在输入的文本。
  useEffect(() => {
    setKeywordDraft(value.keyword ?? '');
  }, [value.keyword]);

  /** 唯一上抛出口：任一筛选变更都把 page 重置为 1（设计 §3.4）。 */
  function emit(patch: Partial<AuditListQuery>): void {
    props.onChange({ ...patch, page: 1 });
  }

  /** 刷新前提交关键字草稿：条件变化走 emit（复位第 1 页），未变才按当前页重取。 */
  function refresh(): void {
    const keyword = keywordDraft || undefined;
    if (keyword === (value.keyword ?? undefined)) {
      props.onRefresh();
      return;
    }
    emit({ keyword });
  }

  const timeRange: Date[] =
    value.startTime && value.endTime
      ? [new Date(value.startTime), new Date(value.endTime)]
      : [];

  return (
    <>
      <Input
        data-testid="audit-filter-keyword"
        style={{ width: 340, maxWidth: '100%' }}
        maxLength={128}
        showClear
        aria-label={t('audit.filter.keyword')}
        placeholder={t('audit.filter.keyword')}
        value={keywordDraft}
        onChange={setKeywordDraft}
        onEnterPress={() => emit({ keyword: keywordDraft || undefined })}
      />
      <Select
        data-testid="audit-filter-auditType"
        style={{ width: 150 }}
        showClear
        placeholder={t('audit.filter.auditType')}
        value={value.auditType ?? undefined}
        optionList={AUDIT_TYPES.map((type) => ({
          value: type,
          label: t(`audit.auditType.${type}`)
        }))}
        onChange={(raw) =>
          emit({ auditType: (raw as AuditListQuery['auditType']) ?? undefined })
        }
      />
      {(resources.length > 1 || value.resourceType) && <Select
        data-testid="audit-filter-resourceType"
        style={{ width: 180 }}
        showClear
        placeholder={t('audit.filter.resourceType')}
        value={value.resourceType ?? undefined}
        optionList={resources.map((type) => ({
          value: type,
          label: RESOURCE_TYPE_LABELS.has(type) ? t(`audit.resourceType.${type}`) : type
        }))}
        onChange={(raw) => emit({ resourceType: (raw as string) ?? undefined })}
      />}
      {(statuses.length > 0 || value.resultStatus) && <Select
        data-testid="audit-filter-resultStatus"
        style={{ width: 130 }}
        showClear
        placeholder={t('audit.filter.resultStatus')}
        value={value.resultStatus ?? undefined}
        optionList={statuses.map((status) => ({
          value: status,
          label: RESULT_STATUS_LABELS.has(status) ? t(`audit.resultStatus.${status}`) : status
        }))}
        onChange={(raw) => emit({ resultStatus: (raw as string) ?? undefined })}
      />}
      <DateRangeFilter
        testId="audit-filter-time"
        label={t('audit.filter.time')}
        value={timeRange}
        onChange={(days) => {
          emit({ startTime: toIsoStart(days[0]), endTime: toIsoEndOfDay(days[1]) });
        }}
      />
      <ListActionButton data-testid="audit-reset" onClick={() => props.onReset()} action="reset" />
      <ListActionButton data-testid="audit-refresh" onClick={refresh} action="refresh" />
    </>
  );
}
