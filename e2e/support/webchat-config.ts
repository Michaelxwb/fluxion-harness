import { randomUUID } from 'node:crypto';
import { mkdirSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import type { PlaywrightTestConfig } from '@playwright/test';

import { browserConfig, freezeOffset, loopback, preview, server, uvicorn } from './browser-config';
import { ADMIN_PASSWORD, ADMIN_TENANT, ADMIN_USER, useIsolatedDatastores } from './isolated-datastores';
import { WEBCHAT_ENV } from './webchat-fixtures';

export const KEY_SCENARIOS = /S-101|S-102|S-103|S-108|S-109|S-112|S-114|E-20|E-101|E-110|S-115|S-116|S-117/;

function prepareWebchat() {
  const offset = freezeOffset(WEBCHAT_ENV.offset, 40);
  const ports = {
    console: 10000 + offset, runtime: 10100 + offset, worker: 10200 + offset,
    gateway: 10300 + offset, probe: 10400 + offset, proxy: 10500 + offset, preview: 10600 + offset
  };
  const root = process.env.E2E_WEBCHAT_WORK_ROOT ?? path.join(os.tmpdir(), `muad-webchat-e2e-${offset}`);
  const runtimeCache = path.join(root, 'skill-cache', 'agent-runtime');
  const workerCache = path.join(root, 'skill-cache', 'agent-worker');
  mkdirSync(runtimeCache, { recursive: true });
  mkdirSync(workerCache, { recursive: true });

  // 浏览器和夹具共享预置管理员所在租户。网关重启也从父进程继承同一个内部令牌。
  const token = process.env.E2E_WEBCHAT_INTERNAL_TOKEN ??= `webchat-e2e-${randomUUID()}`;
  Object.assign(process.env, {
    [WEBCHAT_ENV.baseURL]: loopback(ports.proxy),
    [WEBCHAT_ENV.proxyURL]: loopback(ports.proxy),
    [WEBCHAT_ENV.consoleURL]: loopback(ports.console),
    [WEBCHAT_ENV.gatewayURL]: loopback(ports.gateway),
    [WEBCHAT_ENV.runtimeURL]: loopback(ports.runtime),
    [WEBCHAT_ENV.workerURL]: loopback(ports.worker),
    [WEBCHAT_ENV.modelProbeURL]: loopback(ports.probe),
    [WEBCHAT_ENV.previewURL]: loopback(ports.preview),
    [WEBCHAT_ENV.tenant]: ADMIN_TENANT,
    [WEBCHAT_ENV.adminUser]: ADMIN_USER,
    [WEBCHAT_ENV.adminPassword]: ADMIN_PASSWORD
  });
  return { ports, token, runtimeCache, workerCache };
}

export function webchatConfig(): PlaywrightTestConfig {
  useIsolatedDatastores();
  const { ports, token, runtimeCache, workerCache } = prepareWebchat();
  // 模型出网尊重宿主代理，栈内回环请求必须直连本地探针。
  const direct = { NO_PROXY: '127.0.0.1,localhost', no_proxy: '127.0.0.1,localhost' };
  const auth = { ...direct, DEFAULT_TENANT_ID: ADMIN_TENANT, INTERNAL_SERVICE_TOKEN: token };
  const api = loopback(ports.console);
  const runtime = loopback(ports.runtime);
  const gateway = loopback(ports.gateway);
  const proxy = loopback(ports.proxy);
  return {
    ...browserConfig('./tests/webchat', proxy, 210_000),
    webServer: [
      uvicorn('muad_console_platform.main:app --app-dir apps/console-platform/backend/src', ports.console, {
        ...auth, AGENT_RUNTIME_URL: runtime, AGENT_WORKER_URL: loopback(ports.worker), IM_GATEWAY_URL: gateway
      }),
      uvicorn('muad_agent_runtime.main:app', ports.runtime, {
        ...auth, CONSOLE_PLATFORM_URL: api, IM_GATEWAY_URL: gateway, SKILL_CACHE_ROOT: runtimeCache,
        RUN_REAPER_INTERVAL_SEC: '1'
      }),
      uvicorn('muad_agent_worker.main:app --app-dir apps/agent-worker/src', ports.worker, {
        ...auth, CONSOLE_PLATFORM_URL: api, AGENT_RUNTIME_URL: runtime,
        IM_GATEWAY_URL: gateway, SKILL_CACHE_ROOT: workerCache
      }),
      uvicorn('muad_im_gateway.main:app --app-dir apps/im-gateway/src', ports.gateway, {
        ...auth, CONSOLE_PLATFORM_URL: api, AGENT_RUNTIME_URL: runtime, BOT_SNAPSHOT_POLL_SEC: '1'
      }),
      server(
        `uv run python -m tests.acceptance.capacity.probes --host 127.0.0.1 --port ${ports.probe}`,
        `${loopback(ports.probe)}/healthz`, 60_000, direct
      ),
      // 入口代理读取 ingress.yaml，同源分流到构建产物和真实 Gateway。
      server(
        `uv run python -m tests.acceptance.capacity.stack proxy --host 127.0.0.1 --port ${ports.proxy} ` +
          `--backend console-platform=${loopback(ports.preview)} --backend im-gateway=${gateway}`,
        `${proxy}/__proxy__/state`, 60_000, direct
      ),
      preview(api, ports.preview, direct)
    ]
  };
}
