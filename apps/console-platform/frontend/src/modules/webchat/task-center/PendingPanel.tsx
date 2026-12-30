/**
 * 待处理视图（design frontend §3.6、§3.3 CMP-06；TASK-028）。
 *
 * HUMAN 与 NEEDS_ATTENTION 是两类事实：前者要用户在 `input_schema` 上给出答案，后者只是
 * 任务卡在需要修复的依赖上（不生成表单）。两者同一次服务端分页，靠 `kind` 过滤。
 * 组件是展示层：不发请求、不读 URL；提交与刷新由页面注入。
 */

import { Banner, Button, Empty, Input, Skeleton, Typography } from '@douyinfe/semi-ui';
import { useId, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { newRequestId } from '../../../api/client';
import { DateTimeText } from '../../../components/common/DateTimeText';
import { PaginationFooter } from '../../../components/common/PaginationFooter';
import type { AttentionPendingItem, HumanPendingItem } from '../types';
import type { PendingState, Submission } from './pendingState';

export interface PendingPanelProps {
  state: PendingState;
  onRespond(interactionId: string, response: Record<string, unknown>, idempotencyKey: string): void;
  onRefresh(): void;
  onPage(page: number): void;
  onResume(scheduleId: string): void;
  onOpenSchedule(scheduleId: string): void;
}

/** 错误码 → 词条键的静态映射：动态拼接键会让 i18n 死键检查与翻译提取都失效。 */
const PENDING_ERROR_KEYS: Record<string, string> = {
  HUMAN_INTERACTION_EXPIRED: 'chat.taskCenter.pending.error.HUMAN_INTERACTION_EXPIRED',
  EXECUTION_NOT_RESUMABLE: 'chat.taskCenter.pending.error.EXECUTION_NOT_RESUMABLE',
  UNKNOWN: 'chat.taskCenter.pending.error.unknown'
};

/** `input_schema` 只用来**生成表单**：真正的校验在服务端，这里只做必填提示。 */
type SchemaField = { name: string; required: boolean; options: string[] | null };

export function schemaFields(schema: Record<string, unknown> | null): SchemaField[] {
  if (!schema || typeof schema !== 'object') return [];
  const properties = (schema as { properties?: Record<string, unknown> }).properties;
  const required = new Set(
    Array.isArray((schema as { required?: unknown }).required)
      ? ((schema as { required: string[] }).required as string[])
      : []
  );
  if (!properties || typeof properties !== 'object') return [];
  return Object.entries(properties).map(([name, raw]) => {
    const spec = (raw ?? {}) as { enum?: unknown };
    const options = Array.isArray(spec.enum) ? spec.enum.map(String) : null;
    return { name, required: required.has(name), options };
  });
}

function AnswerField(props: {
  field: SchemaField;
  freeText: boolean;
  value: string;
  missing: boolean;
  disabled: boolean;
  onChange(value: string): void;
}) {
  const { t } = useTranslation();
  const errorId = useId();
  return (
    <label className="task-center-pending-field">
      <span>
        {props.freeText ? t('chat.taskCenter.pending.freeText') : props.field.name}
        {props.field.required ? ' *' : ''}
      </span>
      <Input
        value={props.value}
        disabled={props.disabled}
        onChange={props.onChange}
        placeholder={props.freeText ? t('chat.taskCenter.pending.freeTextPlaceholder') : undefined}
        aria-invalid={props.missing}
        aria-describedby={props.missing ? errorId : undefined}
      />
      {props.missing ? (
        <span id={errorId} role="alert" className="task-center-pending-field-error">
          {t('chat.taskCenter.pending.required')}
        </span>
      ) : null}
    </label>
  );
}

function AnswerActions(props: {
  id: string;
  submission: Submission | undefined;
  onSubmit(): void;
}) {
  const { t } = useTranslation();
  const { submission } = props;
  return (
    <>
      {submission?.phase === 'ERROR' && (
        <Banner
          type="danger"
          description={t(PENDING_ERROR_KEYS[submission.errorCode] ?? PENDING_ERROR_KEYS.UNKNOWN)}
        />
      )}
      {submission?.phase === 'ANSWERED' && (
        <Typography.Text type="success">{t('chat.taskCenter.pending.answered')}</Typography.Text>
      )}
      <Button
        theme="solid"
        type="primary"
        loading={submission?.phase === 'SUBMITTING'}
        disabled={submission?.phase === 'ANSWERED'}
        onClick={props.onSubmit}
        data-testid={`pending-submit-${props.id}`}
      >
        {t('chat.taskCenter.pending.submit')}
      </Button>
    </>
  );
}

function HumanCard(props: {
  item: HumanPendingItem;
  submission: Submission | undefined;
  onRespond: PendingPanelProps['onRespond'];
}) {
  const { t } = useTranslation();
  const fields = schemaFields(props.item.input_schema);
  const freeText = fields.length === 0;
  if (freeText) fields.push({ name: 'answer', required: true, options: null });
  const [values, setValues] = useState<Record<string, string>>({});
  const [missing, setMissing] = useState<string[]>([]);
  const id = props.item.interaction_id;
  const locked = props.submission?.phase === 'SUBMITTING' || props.submission?.phase === 'ANSWERED';

  function submit(): void {
    const absent = fields.filter(field => field.required && !values[field.name]?.trim());
    setMissing(absent.map(field => field.name));
    if (locked || absent.length > 0) return;
    const response = Object.fromEntries(fields.map(field => [field.name, values[field.name] ?? '']));
    props.onRespond(id, response, newRequestId());
  }

  return (
    <li className="task-center-pending-item" data-testid={`pending-human-${id}`}>
      <div className="task-center-pending-head">
        <Button theme="borderless" onClick={() => undefined} className="task-center-pending-name">
          {props.item.schedule_name}
        </Button>
        <Typography.Text type="tertiary" size="small">
          {t('chat.taskCenter.pending.deadline')} <DateTimeText value={props.item.deadline_at} />
        </Typography.Text>
      </div>
      <Typography.Paragraph>{props.item.question}</Typography.Paragraph>
      {fields.map(field => (
        <AnswerField
          key={field.name}
          field={field}
          freeText={freeText}
          value={values[field.name] ?? ''}
          missing={missing.includes(field.name)}
          disabled={locked}
          onChange={value => setValues(current => ({ ...current, [field.name]: value }))}
        />
      ))}
      <AnswerActions id={id} submission={props.submission} onSubmit={submit} />
    </li>
  );
}

function AttentionCard(props: {
  item: AttentionPendingItem;
  onResume: PendingPanelProps['onResume'];
  onOpenSchedule: PendingPanelProps['onOpenSchedule'];
}) {
  const { t } = useTranslation();
  return (
    <li
      className="task-center-pending-item"
      data-testid={`pending-attention-${props.item.schedule_id}`}
    >
      <div className="task-center-pending-head">
        <Button theme="borderless" onClick={() => props.onOpenSchedule(props.item.schedule_id)}>
          {props.item.schedule_name}
        </Button>
      </div>
      <Typography.Text type="warning">{props.item.reason}</Typography.Text>
      <Typography.Paragraph type="tertiary">{props.item.action}</Typography.Paragraph>
      <Button onClick={() => props.onResume(props.item.schedule_id)}>
        {t('chat.taskCenter.actions.resume')}
      </Button>
    </li>
  );
}

function EmptyPending(props: PendingPanelProps) {
  const { t } = useTranslation();
  const { state } = props;
  if (state.phase === 'LOADING') {
    return (
      <div className="task-center-pending">
        <Skeleton placeholder={<Skeleton.Paragraph rows={4} />} loading />
      </div>
    );
  }
  if (state.phase === 'ERROR') {
    return (
      <div className="task-center-pending">
        <Banner
          type="danger"
          description={t('chat.taskCenter.pending.loadFailed')}
        >
          <Button size="small" onClick={props.onRefresh}>
            {t('chat.taskCenter.refresh')}
          </Button>
        </Banner>
      </div>
    );
  }
  return (
    <div className="task-center-pending">
      <Empty description={t('chat.taskCenter.pending.empty')} />
    </div>
  );
}

export function PendingPanel(props: PendingPanelProps) {
  const { state } = props;
  if (state.items.length === 0) return <EmptyPending {...props} />;
  return (
    <div className="task-center-pending">
      <ul className="task-center-pending-list">
        {state.items.map((item) =>
          item.kind === 'HUMAN' ? (
            <HumanCard
              key={`human-${item.interaction_id}`}
              item={item}
              submission={state.submissions.get(item.interaction_id)}
              onRespond={props.onRespond}
            />
          ) : (
            <AttentionCard
              key={`attention-${item.schedule_id}`}
              item={item}
              onResume={props.onResume}
              onOpenSchedule={props.onOpenSchedule}
            />
          )
        )}
      </ul>
      <PaginationFooter
        page={state.page}
        pageSize={state.pageSize}
        total={state.total}
        onPageChange={props.onPage}
      />
    </div>
  );
}
