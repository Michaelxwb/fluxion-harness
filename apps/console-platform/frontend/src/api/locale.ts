import type { SupportedLocale } from '../i18n';

/**
 * API `msg` 的语言来源：租户默认语言（登录/会话/入口快照），不是页面语言。
 * 页面 UI 的 i18n 仍读 `currentLocale()`；两者刻意分离。
 *
 * 独立于 HTTP 客户端：settings hook 等非 service 层只允许导入本模块改语言，
 * 不得为了改语言去 import `api/client`（RULE-front-001 的共享客户端边界）。
 */
let apiLocale: SupportedLocale | null = null;

export function setApiLocale(locale: string | null | undefined): void {
  apiLocale = locale === 'en-US' || locale === 'zh-CN' ? locale : null;
}

export function currentApiLocale(): SupportedLocale {
  return apiLocale ?? 'zh-CN';
}
