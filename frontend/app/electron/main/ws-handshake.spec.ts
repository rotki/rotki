// @vitest-environment node
import type { LogService } from '@electron/main/log-service';
import http from 'node:http';
import { LOOPBACK_HOST } from '@shared/loopback';
import { selectPort } from '@shared/port-utils';
import { createMock } from '@test/utils/create-mock';
import { afterEach, describe, expect, it, type Mock, vi } from 'vitest';
import { WebSocket } from 'ws';
import { WEBSOCKET_PATH } from './wallet-bridge-ws-types';
import { admitsBridgeClient, WalletBridgeWebSocketServer } from './ws';

const PAGE_PORT = 40010;

describe('electron/main/ws handshake', () => {
  let server: WalletBridgeWebSocketServer | undefined;
  let pagePort: number;
  let warn: Mock<LogService['warn']>;

  afterEach(async () => {
    vi.restoreAllMocks();
    await server?.stop();
    server = undefined;
  });

  async function startServer(): Promise<number> {
    const port = await selectPort(45011, LOOPBACK_HOST);
    pagePort = port - 1;
    warn = vi.fn<LogService['warn']>();
    server = new WalletBridgeWebSocketServer(createMock<LogService>({
      debug: vi.fn(),
      error: vi.fn(),
      info: vi.fn(),
      warn,
    }));
    await server.start(port);
    return port;
  }

  async function handshake(port: number, headers: Record<string, string>): Promise<'open' | number> {
    return new Promise((resolve, reject) => {
      const client = new WebSocket(`ws://127.0.0.1:${port}${WEBSOCKET_PATH}`, { headers });
      client.once('open', () => {
        client.close();
        resolve('open');
      });
      client.once('unexpected-response', (_req, res) => resolve(res.statusCode ?? 0));
      client.once('error', reject);
    });
  }

  it('should listen on the loopback interface only', async () => {
    const listen = vi.spyOn(http.Server.prototype, 'listen');

    await startServer();

    expect(listen).toHaveBeenCalledOnce();
    expect(listen.mock.calls[0]?.[1]).toBe('127.0.0.1');
  });

  it('should accept a handshake from the bridge page', async () => {
    const port = await startServer();

    await expect(handshake(port, { origin: `http://127.0.0.1:${pagePort}` })).resolves.toBe('open');
    await expect(handshake(port, { origin: `http://localhost:${pagePort}` })).resolves.toBe('open');
  });

  it('should refuse a handshake from another origin', async () => {
    const port = await startServer();

    await expect(handshake(port, { origin: 'https://attacker.example' })).resolves.toBe(401);
    await expect(handshake(port, { origin: `http://127.0.0.1:${pagePort + 5}` })).resolves.toBe(401);
    await expect(handshake(port, {})).resolves.toBe(401);
  });

  it('should log a refused client only once', async () => {
    const port = await startServer();

    await handshake(port, { origin: 'https://attacker.example' });
    await handshake(port, { origin: 'https://attacker.example' });

    expect(warn).toHaveBeenCalledExactlyOnceWith(`Refused a wallet bridge connection from origin https://attacker.example on host 127.0.0.1:${port}`);
  });

  it('should refuse a handshake addressed to a foreign host', async () => {
    const port = await startServer();

    await expect(handshake(port, {
      host: `rebind.attacker.example:${port}`,
      origin: `http://127.0.0.1:${pagePort}`,
    })).resolves.toBe(401);
  });
});

describe('admitsBridgeClient', () => {
  it.each([
    [`http://127.0.0.1:${PAGE_PORT}`, '127.0.0.1:40011', true],
    [`http://localhost:${PAGE_PORT}`, 'localhost:40011', true],
    [`http://127.0.0.1:${PAGE_PORT}`, '[::1]:40011', true],
    ['https://attacker.example', '127.0.0.1:40011', false],
    [`https://127.0.0.1:${PAGE_PORT}`, '127.0.0.1:40011', false],
    [`http://127.0.0.1:${PAGE_PORT}.attacker.example`, '127.0.0.1:40011', false],
    ['null', '127.0.0.1:40011', false],
    [undefined, '127.0.0.1:40011', false],
    [`http://127.0.0.1:${PAGE_PORT}`, 'localhost.attacker.example:40011', false],
    [`http://127.0.0.1:${PAGE_PORT}`, 'attacker@localhost:40011', false],
    [`http://127.0.0.1:${PAGE_PORT}`, undefined, false],
  ])('origin %s on host %s is admitted: %s', (origin, host, expected) => {
    expect(admitsBridgeClient({ headers: { host, origin } }, PAGE_PORT)).toBe(expected);
  });
});
