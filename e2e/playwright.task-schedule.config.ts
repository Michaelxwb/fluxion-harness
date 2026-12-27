import { defineConfig } from '@playwright/test';
import { taskScheduleConfig } from './support/task-schedule-config';

export default defineConfig(taskScheduleConfig());
