import { randomUUID } from 'node:crypto';
import type { PlaywrightTestConfig } from '@playwright/test';

import { browserConfig, loopback, uvicorn } from './browser-config';
import { useIsolatedDatastores } from './isolated-datastores';

export const KEY_SCENARIOS =
  /S-FE-02 确认前不发请求|S-FE-07|S-FE-08|S-FE-01|B-138 暂停\/恢复\/删除/;

export function taskScheduleConfig(): PlaywrightTestConfig {
  useIsolatedDatastores();
  const worker = 8123;
  const api = 8124;
  const token = process.env.INTERNAL_SERVICE_TOKEN ??= randomUUID();
  const auth = { DEFAULT_TENANT_ID: 'e2e-browser', INTERNAL_SERVICE_TOKEN: token };
  return {
    ...browserConfig('./tests/task-schedule', loopback(api)),
    webServer: [
      uvicorn('muad_agent_worker.main:app --app-dir apps/agent-worker/src', worker, auth),
      uvicorn('tests.e2e.app:app', api, { ...auth, AGENT_WORKER_URL: loopback(worker) })
    ]
  };
}
