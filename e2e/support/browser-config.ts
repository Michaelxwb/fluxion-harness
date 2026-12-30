import type { PlaywrightTestConfig } from '@playwright/test';
import { ISOLATED_DATASTORES_TEARDOWN } from './isolated-datastores';

// 每个 worker 都会重新求值配置。场景号或父进程 PID 只参与第一次选端口。
export function freezeOffset(key: string, modulus: number): number {
  const scenario = /[SEB]-(\d+)/.exec(process.argv.join(' '));
  const offset = Number(process.env[key] ?? scenario?.[1] ?? process.pid % modulus);
  process.env[key] = String(offset);
  return offset;
}

export function loopback(port: number): string {
  return `http://127.0.0.1:${port}`;
}

// 同一域共用租户夹具，整租户清理不能与其他用例并发。
export function browserConfig(testDir: string, baseURL: string, timeout = 120_000): PlaywrightTestConfig {
  return {
    globalTeardown: ISOLATED_DATASTORES_TEARDOWN,
    testDir,
    timeout,
    retries: 0,
    workers: 1,
    reporter: [['list']],
    use: { baseURL, channel: 'chrome', locale: 'zh-CN', timezoneId: 'Asia/Shanghai', trace: 'retain-on-failure' }
  };
}

type Server = Exclude<PlaywrightTestConfig['webServer'], unknown[] | undefined>;

export function server(command: string, url: string, timeout: number, env?: Record<string, string>): Server {
  const service = { command, cwd: '..', url, reuseExistingServer: false, timeout };
  if (!env) return service;
  const values = Object.entries(process.env).filter((pair): pair is [string, string] => pair[1] !== undefined);
  return { ...service, env: { ...Object.fromEntries(values), ...env } };
}

export function uvicorn(app: string, port: number, env: Record<string, string>): Server {
  return server(
    `uv run uvicorn ${app} --host 127.0.0.1 --port ${port}`, `${loopback(port)}/healthz`, 120_000, env
  );
}

export function preview(api: string, port: number, env?: Record<string, string>): Server {
  return server(
    `MUAD_API_TARGET=${api} npm --prefix apps/console-platform/frontend run preview ` +
      `-- --host 127.0.0.1 --port ${port} --strictPort`,
    loopback(port), 180_000, env
  );
}
