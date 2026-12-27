import { defineConfig } from '@playwright/test';
import { KEY_SCENARIOS, runObservabilityConfig } from './support/run-observability-config';

export default defineConfig({ ...runObservabilityConfig(), grepInvert: KEY_SCENARIOS });
