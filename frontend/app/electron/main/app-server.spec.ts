// @vitest-environment node
import type { LogService } from '@electron/main/log-service';
import fs from 'node:fs/promises';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { LOOPBACK_HOST } from '@shared/loopback';
import { selectPort } from '@shared/port-utils';
import { createMock } from '@test/utils/create-mock';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AppServer } from './app-server';

vi.mock('@electron/main/dev-server-url', () => ({ getDevServerUrl: (): undefined => undefined }));

describe('electron/main/app-server', () => {
  let baseDirectory: string;
  let server: AppServer | undefined;

  beforeEach(async () => {
    baseDirectory = await fs.mkdtemp(path.join(os.tmpdir(), 'app-server-'));
    await fs.writeFile(path.join(baseDirectory, 'index.html'), '<html>bridge</html>');
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    server?.stop();
    server = undefined;
    await fs.rm(baseDirectory, { force: true, recursive: true });
  });

  async function startServer(): Promise<number> {
    const port = await selectPort(45110, LOOPBACK_HOST);
    server = new AppServer(createMock<LogService>({ error: vi.fn(), info: vi.fn(), warn: vi.fn() }), baseDirectory);
    await server.start(port);
    return port;
  }

  it('should listen on the loopback interface only', async () => {
    const listen = vi.spyOn(http.Server.prototype, 'listen');

    await startServer();

    expect(listen).toHaveBeenCalledOnce();
    expect(listen.mock.calls[0]?.[1]).toBe('127.0.0.1');
  });

  it('should serve the bridge page on the loopback address', async () => {
    const port = await startServer();

    const response = await fetch(`http://127.0.0.1:${port}/#/wallet-bridge`);

    expect(response.status).toBe(200);
    await expect(response.text()).resolves.toBe('<html>bridge</html>');
  });

  it('should refuse a request addressed to a foreign host', async () => {
    const port = await startServer();

    const status = await new Promise<number | undefined>((resolve, reject) => {
      http.get(`http://127.0.0.1:${port}/`, { headers: { host: `rebind.attacker.example:${port}` } }, (res) => {
        res.resume();
        resolve(res.statusCode);
      }).once('error', reject);
    });

    expect(status).toBe(403);
  });
});
