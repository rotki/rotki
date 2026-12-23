import { afterEach, describe, expect, it, vi } from 'vitest';
import { getDevServerUrl } from './dev-server-url';

vi.mock('electron', () => ({ app: { isPackaged: false } }));

describe('getDevServerUrl', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('should read the url from the environment of an unpackaged run', () => {
    vi.stubEnv('VITE_DEV_SERVER_URL', 'http://localhost:8082/');

    expect(getDevServerUrl(false)).toBe('http://localhost:8082/');
  });

  it('should ignore the environment in a packaged app', () => {
    vi.stubEnv('VITE_DEV_SERVER_URL', 'http://localhost:8082/');

    expect(getDevServerUrl(true)).toBeUndefined();
  });

  it('should treat an empty value as no dev server', () => {
    vi.stubEnv('VITE_DEV_SERVER_URL', '');

    expect(getDevServerUrl(false)).toBeUndefined();
  });

  it('should default to whether electron reports the app as packaged', () => {
    vi.stubEnv('VITE_DEV_SERVER_URL', 'http://localhost:8083/');

    expect(getDevServerUrl()).toBe('http://localhost:8083/');
  });
});
