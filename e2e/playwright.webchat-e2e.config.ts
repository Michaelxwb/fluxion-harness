import { defineConfig } from '@playwright/test';
import { KEY_SCENARIOS, webchatConfig } from './support/webchat-config';

export default defineConfig({
  ...webchatConfig(),
  grep: KEY_SCENARIOS,
  expect: { timeout: 5_000 * Number(process.env.E2E_WAIT_SCALE ?? '1') }
});
