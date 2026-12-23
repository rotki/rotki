// @vitest-environment node
import type { LogService } from '@electron/main/log-service';
import http from 'node:http';
import { createMock } from '@test/utils/create-mock';
import { afterEach, describe, expect, it, type Mock, vi } from 'vitest';
import { AddressImportServer } from './address-import-server';

describe('addressImportServer', () => {
  let server: AddressImportServer | undefined;

  afterEach(() => {
    vi.restoreAllMocks();
    server?.stop();
    server = undefined;
  });

  async function startServer(cb: Mock = vi.fn(), maxContentLength?: number): Promise<string> {
    server = new AddressImportServer(createMock<LogService>(), maxContentLength);
    const port = await server.start(cb, 0);
    return `http://127.0.0.1:${port}`;
  }

  it('should listen on the loopback interface only', async () => {
    const listen = vi.spyOn(http.Server.prototype, 'listen');

    await startServer();

    expect(listen).toHaveBeenCalledOnce();
    expect(listen.mock.calls[0]?.[1]).toBe('127.0.0.1');
  });

  it('should share one server between concurrent starts', async () => {
    const listen = vi.spyOn(http.Server.prototype, 'listen');
    server = new AddressImportServer(createMock<LogService>());

    const ports = await Promise.all([server.start(vi.fn(), 0), server.start(vi.fn(), 0)]);

    expect(listen).toHaveBeenCalledOnce();
    expect(ports[0]).toBe(ports[1]);
  });

  it('should refuse a request addressed to a foreign host', async () => {
    const cb = vi.fn();
    const base = await startServer(cb);

    const status = await new Promise<number | undefined>((resolve, reject) => {
      const req = http.request(`${base}/import`, {
        headers: { 'content-type': 'application/json', 'host': 'rebind.attacker.example' },
        method: 'POST',
      }, (res) => {
        res.resume();
        resolve(res.statusCode);
      });
      req.once('error', reject);
      req.end(JSON.stringify({ addresses: ['0x0'] }));
    });

    expect(status).toBe(403);
    expect(cb).not.toHaveBeenCalled();
  });

  it('should reject a request whose content length exceeds the limit', async () => {
    const base = await startServer(vi.fn(), 10);
    const res = await fetch(`${base}/import`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ addresses: ['0xabc', '0xdef', '0x123'] }),
    });
    expect(res.status).toBe(400);
    expect(JSON.parse(await res.text())).toStrictEqual({ message: 'Only requests up to 0.0MB are allowed' });
  });

  it('should reject an import with a non-json content type', async () => {
    const base = await startServer();
    const res = await fetch(`${base}/import`, {
      method: 'POST',
      headers: { 'content-type': 'text/plain' },
      body: '{}',
    });
    expect(res.status).toBe(400);
    expect(JSON.parse(await res.text())).toStrictEqual({ message: 'Invalid content type' });
    expect(server?.isListening()).toBe(true);
  });

  it('should invoke the callback with the parsed addresses', async () => {
    const cb = vi.fn();
    const base = await startServer(cb);
    const res = await fetch(`${base}/import`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ addresses: ['0xabc', '0xdef'] }),
    });
    expect(res.status).toBe(200);
    expect(cb).toHaveBeenCalledWith(['0xabc', '0xdef']);
    expect(server?.isListening()).toBe(false);
  });

  it('should reject malformed json on import', async () => {
    const base = await startServer();
    const res = await fetch(`${base}/import`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: '{ not valid json',
    });
    expect(res.status).toBe(400);
    expect(JSON.parse(await res.text())).toStrictEqual({ message: 'Malformed JSON' });
    expect(server?.isListening()).toBe(true);
  });

  it('should reject an import payload without an addresses array', async () => {
    const cb = vi.fn();
    const base = await startServer(cb);
    const res = await fetch(`${base}/import`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ notAddresses: true }),
    });
    expect(res.status).toBe(400);
    expect(JSON.parse(await res.text())).toStrictEqual({ message: 'Invalid request schema' });
    expect(cb).not.toHaveBeenCalled();
    expect(server?.isListening()).toBe(true);
  });

  it('should return 404 for a non-whitelisted path', async () => {
    const base = await startServer();
    const res = await fetch(`${base}/etc/passwd`);
    expect(res.status).toBe(404);
    expect(JSON.parse(await res.text())).toStrictEqual({ message: 'Resource not found' });
  });
});
