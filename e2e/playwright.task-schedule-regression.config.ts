import { defineConfig } from '@playwright/test';
import { KEY_SCENARIOS, taskScheduleConfig } from './support/task-schedule-config';

export default defineConfig({ ...taskScheduleConfig(), grepInvert: KEY_SCENARIOS });
