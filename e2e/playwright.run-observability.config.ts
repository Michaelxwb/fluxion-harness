import { defineConfig } from '@playwright/test';
import { runObservabilityConfig } from './support/run-observability-config';

export default defineConfig(runObservabilityConfig());
