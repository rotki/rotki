// @vitest-environment node
import type { LogService } from '@electron/main/log-service';
import { createMock } from '@test/utils/create-mock';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WalletImportHandlers } from './wallet-import-handlers';

const { openExternal } = vi.hoisted(() => ({
  openExternal: vi.fn<(url: string) => Promise<void>>(),
}));

vi.mock('electron', () => ({ shell: { openExternal } }));

describe('electron/main/ipc-handlers/wallet-import-handlers', () => {
  let handlers: WalletImportHandlers;

  beforeEach(() => {
    vi.clearAllMocks();
    openExternal.mockResolvedValue(undefined);
    handlers = new WalletImportHandlers(createMock<LogService>({ error: vi.fn(), info: vi.fn() }));
  });

  afterEach(() => {
    vi.useRealTimers();
    handlers.cleanup();
  });

  async function pageUrl(): Promise<string> {
    await vi.waitFor(() => expect(openExternal).toHaveBeenCalled());
    const url = openExternal.mock.calls[0]?.[0];
    expect(url).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
    return url ?? '';
  }

  async function submit(url: string, addresses: string[]): Promise<number> {
    const response = await fetch(`${url}/import`, {
      body: JSON.stringify({ addresses }),
      headers: { 'Content-Type': 'application/json' },
      method: 'POST',
    });
    return response.status;
  }

  it('should give every concurrent caller the one submitted result', async () => {
    const first = handlers.importFromWallet();
    const url = await pageUrl();
    const second = handlers.importFromWallet();

    await expect(submit(url, ['0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12'])).resolves.toBe(200);

    const expected = { addresses: ['0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12'] };
    await expect(first).resolves.toStrictEqual(expected);
    await expect(second).resolves.toStrictEqual(expected);
    expect(openExternal).toHaveBeenCalledTimes(2);
    expect(openExternal).toHaveBeenLastCalledWith(url);
  });

  it('should start a fresh import once the previous one settled', async () => {
    const first = handlers.importFromWallet();
    const url = await pageUrl();
    await submit(url, ['0x1']);
    await first;

    await expect(fetch(url)).rejects.toThrow();

    openExternal.mockClear();
    const next = handlers.importFromWallet();
    const nextUrl = await pageUrl();
    await submit(nextUrl, ['0x2']);
    await expect(next).resolves.toStrictEqual({ addresses: ['0x2'] });
  });

  it('should time out every concurrent caller together', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const first = handlers.importFromWallet();
    await pageUrl();
    const second = handlers.importFromWallet();

    await vi.advanceTimersByTimeAsync(120000);

    await expect(first).resolves.toStrictEqual({ error: 'waiting timeout' });
    await expect(second).resolves.toStrictEqual({ error: 'waiting timeout' });
  });
});
