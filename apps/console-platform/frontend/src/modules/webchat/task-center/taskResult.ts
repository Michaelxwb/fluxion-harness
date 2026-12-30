import type { TFunction } from 'i18next';

// 执行记录的诊断原文不会随界面语言切换，只在详情中按需展开。
const FAILURE_KEYS = new Map([
  ['SKILL_OUTPUT_CONTRACT_VIOLATION', 'chat.taskCenter.execution.reason.SKILL_OUTPUT_CONTRACT_VIOLATION'],
  ['SKILL_EXECUTION_FAILED', 'chat.taskCenter.execution.reason.SKILL_EXECUTION_FAILED'],
  ['TASK_RESULT_UNVERIFIED', 'chat.taskCenter.execution.reason.TASK_RESULT_UNVERIFIED'],
  ['TASK_DEADLINE_EXCEEDED', 'chat.taskCenter.execution.reason.TASK_DEADLINE_EXCEEDED'],
  ['PLATFORM_AUTH_REJECTED', 'chat.taskCenter.execution.reason.PLATFORM_AUTH_REJECTED']
]);

export function taskFailureReason(t: TFunction, code: string | null, showCode = false): string {
  const key = FAILURE_KEYS.get(code ?? '');
  const reason = t(key ?? 'chat.taskCenter.background.result.failed');
  return code && (!key || showCode) ? reason + t('chat.taskCenter.error.codeSuffix', { code }) : reason;
}

/** 结果只做文本化：对象 JSON 化，`null` 显示占位，不解析语义。 */
export function formatResult(result: Record<string, unknown> | null): string {
  if (result === null) return '';
  try {
    return JSON.stringify(result, null, 2);
  } catch (error) {
    return String(result);
  }
}

/** 优先展示结果里的可读正文；没有 `text` 时退回 JSON 化，保持首屏可读。 */
export function resultText(result: Record<string, unknown> | null): string {
  if (result === null) return '';
  const text = result.text;
  if (typeof text === 'string') return text;
  return formatResult(result);
}
