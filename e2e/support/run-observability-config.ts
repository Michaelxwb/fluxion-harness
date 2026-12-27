import { randomUUID } from 'node:crypto';
import { mkdirSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import type { PlaywrightTestConfig } from '@playwright/test';

import { browserConfig, freezeOffset, loopback, preview, uvicorn } from './browser-config';
import { useIsolatedDatastores } from './isolated-datastores';

export const KEY_SCENARIOS = /S-21|S-25|S-26/;

export function runObservabilityConfig(): PlaywrightTestConfig {
  useIsolatedDatastores();
  const offset = freezeOffset('E2E_RUN_OBS_OFFSET', 47);
  const api = 9001 + offset;
  const frontend = 9101 + offset;
  const worker = 9201 + offset;
  const tenant = `run-obs-browser-${offset}`;
  const root = path.join(os.tmpdir(), `muad-run-obs-e2e-${offset}`);
  const artifacts = path.join(root, 'artifacts');
  mkdirSync(artifacts, { recursive: true });

  // 种子在同一隔离库建立两个角色，浏览器从种子文件读取登录信息。
  Object.assign(process.env, {
    E2E_RUN_OBS_TENANT: tenant,
    E2E_RUN_OBS_OTHER_TENANT: `run-obs-other-${offset}`,
    E2E_RUN_OBS_USERNAME: `run-obs-admin-${offset}`,
    E2E_RUN_OBS_PASSWORD: process.env.E2E_RUN_OBS_PASSWORD ?? randomUUID(),
    E2E_RUN_OBS_VIEWER_USERNAME: `run-obs-viewer-${offset}`,
    E2E_RUN_OBS_VIEWER_PASSWORD: process.env.E2E_RUN_OBS_VIEWER_PASSWORD ?? randomUUID(),
    E2E_RUN_OBS_STATE_FILE: path.join(root, 'seed.json'),
    E2E_RUN_OBS_ARTIFACT_ROOT: artifacts
  });
  const token = process.env.INTERNAL_SERVICE_TOKEN ??= randomUUID();
  const auth = { DEFAULT_TENANT_ID: tenant, INTERNAL_SERVICE_TOKEN: token };
  return {
    ...browserConfig('./tests', loopback(frontend)),
    testMatch: ['run-observability.spec.ts'],
    webServer: [
      uvicorn('muad_agent_worker.main:app --app-dir apps/agent-worker/src', worker, auth),
      uvicorn('muad_console_platform.main:app --app-dir apps/console-platform/backend/src', api, {
        ...auth, ARTIFACT_ROOT: artifacts, AGENT_WORKER_URL: loopback(worker)
      }),
      preview(loopback(api), frontend)
    ]
  };
}
