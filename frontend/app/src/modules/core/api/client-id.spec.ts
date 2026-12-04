import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const STORAGE_KEY = 'rotki.client-id';

async function loadGetClientId(): Promise<() => string> {
  vi.resetModules();
  const { getClientId } = await import('./client-id');
  return getClientId;
}

describe('getClientId', () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('should create a 128 bit hex id and keep it in session storage', async () => {
    const getClientId = await loadGetClientId();

    const id = getClientId();

    expect(id).toMatch(/^[\da-f]{32}$/);
    expect(sessionStorage.getItem(STORAGE_KEY)).toBe(id);
  });

  it('should reuse the id stored before a reload of the same window', async () => {
    sessionStorage.setItem(STORAGE_KEY, 'stored-before-reload');
    const getClientId = await loadGetClientId();

    expect(getClientId()).toBe('stored-before-reload');
  });

  it('should give a window with empty session storage a different id', async () => {
    const first = (await loadGetClientId())();
    sessionStorage.clear();

    const second = (await loadGetClientId())();

    expect(second).not.toBe(first);
  });

  it('should keep one id in memory when session storage throws', async () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new DOMException('blocked', 'SecurityError');
    });
    const getClientId = await loadGetClientId();

    const id = getClientId();

    expect(id).toMatch(/^[\da-f]{32}$/);
    expect(getClientId()).toBe(id);
  });
});
