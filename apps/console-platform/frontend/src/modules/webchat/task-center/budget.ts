/** 任务中心与消息共用：预算/差异值只做文本化，不解析、不猜测语义。 */
export function formatDiffValue(value: unknown): string {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value);
  } catch (error) {
    return String(value);
  }
}

/** 预算只展示调用方拿到的键值；未知键保留原始键名（不静默丢弃）。 */
export function budgetEntries(
  budget: Readonly<Record<string, unknown>>
): { key: string; value: string }[] {
  return Object.entries(budget)
    .filter(([, value]) => value !== null && value !== undefined && value !== '')
    .map(([key, value]) => ({ key, value: formatDiffValue(value) }));
}
