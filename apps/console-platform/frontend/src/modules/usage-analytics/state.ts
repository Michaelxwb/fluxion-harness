export type Dimension = 'run' | 'agent' | 'user';
export interface DateWindow { start: string; end: string }
export type Window = { days: 1 | 7 | 30; start?: never; end?: never }
  | (DateWindow & { days?: never });

export type UsageScope = Window & {
  band?: number;
  user_keyword?: string;
  agent_keyword?: string;
};

export const defaultScope: UsageScope = { days: 7 };
export const pageSizes = [50, 100, 200] as const;
export type PageSize = typeof pageSizes[number];

export interface Query {
  dimension: Dimension;
  page: number;
  pageSize: PageSize;
  group?: Exclude<Dimension, 'run'>;
  group_id?: string;
  groupPage?: number;
  groupName?: string;
  slot?: string;
}

export type Controls = { query: Query; update(patch: Partial<Query>): void };

export const initial: Query = { dimension: 'run', page: 1, pageSize: 50 };

export function change(current: Query, patch: Partial<Query>): Query {
  const next = { ...current, page: 1, ...patch };
  if (patch.dimension && !patch.group) {
    delete next.group;
    delete next.group_id;
    delete next.groupPage;
    delete next.groupName;
  }
  return next;
}

export interface Usage {
  inputs?: number | null;
  outputs?: number | null;
  cached?: number | null;
  covered?: number | null;
  known_total?: number | null;
  missing_input?: number;
  missing_output?: number;
}

export function rate(row: Usage, inputs = row.covered) {
  return inputs && row.cached != null ? (100 * row.cached / inputs).toFixed(1) + '%' : '—';
}

export function numberText(value?: number | null) {
  return value == null ? '—' : new Intl.NumberFormat().format(value);
}

export function compactNumberText(value?: number | null, locale = 'zh-CN') {
  return value == null ? '—' : new Intl.NumberFormat(locale, {
    notation: 'compact',
    maximumFractionDigits: 1
  }).format(value);
}

export function bandRange(lower: number, next?: number) {
  return numberText(lower) + (next == null ? '+' : ' – ' + numberText(next - 1));
}

export function formatHourRange(slot: string, showYear = false) {
  const date = slot.slice(showYear ? 0 : 5, 10);
  const hour = slot.slice(11, 13);
  return `${date} ${hour}:00:00 ~ ${hour}:59:59`;
}

export function total(row: Usage) {
  if (row.inputs == null && row.outputs == null) return '—';
  return numberText(row.known_total) + (row.missing_input || row.missing_output ? '*' : '');
}

export function trendInput(row: Usage) {
  return row.inputs == null ? null : row.inputs;
}

function calendarDate(date: Date) {
  const year = date.getFullYear();
  if (!Number.isFinite(year) || year < 1 || year > 9999) return;
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${String(year).padStart(4, '0')}-${month}-${day}`;
}

export function customWindow(range: Date[]): DateWindow | undefined {
  if (range.length !== 2) return;
  const start = calendarDate(range[0]);
  const end = calendarDate(range[1]);
  if (!start || !end || end < start) return;
  return { start, end };
}

export function pickerDates(range?: DateWindow): Date[] {
  return range ? [new Date(`${range.start}T00:00:00`), new Date(`${range.end}T00:00:00`)] : [];
}

export function metrics(rows: (Usage & { requests: number })[]) {
  const requests = rows.reduce((sum, row) => sum + row.requests, 0);
  const sum = (key: keyof Usage) => rows.reduce((count, row) => count + (row[key] ?? 0), 0);
  const inputs = sum('inputs');
  const covered = sum('covered');
  const cached = rows.some(row => row.cached != null) ? sum('cached') : null;
  const known = rows.some(row => row.inputs != null || row.outputs != null);
  const knownTotal = known ? sum('known_total') : null;
  return {
    requests, inputs, outputs: sum('outputs'), covered, cached,
    known_total: knownTotal,
    average: knownTotal == null || !requests ? null : Math.round(knownTotal / requests),
    partial: sum('missing_input') > 0 || sum('missing_output') > 0
  };
}
