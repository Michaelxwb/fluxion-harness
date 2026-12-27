import { defineConfig } from '@playwright/test';
import { KEY_SCENARIOS, webchatConfig } from './support/webchat-config';

// 重启 Gateway 的恢复用例最后执行，避免 worker 重建影响普通回归。
const recovery = /capacity-recovery\.spec\.ts/;

export default defineConfig({
  ...webchatConfig(),
  grepInvert: KEY_SCENARIOS,
  projects: [
    { name: 'webchat-regression', testIgnore: recovery },
    {
      name: 'webchat-regression-destructive',
      testMatch: recovery,
      dependencies: ['webchat-regression']
    }
  ]
});
