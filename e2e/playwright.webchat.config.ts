import { defineConfig } from '@playwright/test';
import { webchatConfig } from './support/webchat-config';

// 场景登记按项目名与能力识别浏览器用例。
export default defineConfig({
  ...webchatConfig(),
  projects: [{ name: 'chromium', metadata: { capabilities: ['browser'] } }]
});
