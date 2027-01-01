import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { RequestTarget } from '@/modules/core/api/constants';
import { RotkiApi } from '@/modules/core/api/rotki-api';
import { HTTPStatus } from '@/modules/core/api/types/http';
import { beginSession } from '@/modules/core/session/session-lifecycle';

describe('session expiry in Colibri', () => {
  const originalLocation = window.location;
  const options = { target: RequestTarget.COLIBRI };
  let api: RotkiApi;

  function expired(): Response {
    return new Response(null, {
      headers: { 'X-Rotki-Session-Expired': '1' },
      status: HTTPStatus.UNAUTHORIZED,
    });
  }

  beforeEach(() => {
    api = new RotkiApi();
    Object.defineProperty(window, 'location', {
      value: { href: 'http://localhost:3000/', origin: 'http://localhost:3000' },
      writable: true,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    Object.defineProperty(window, 'location', { value: originalLocation, writable: true });
  });

  it.each(['get', 'headStatus', 'fetchBlob'] as const)('should reject the expired %s request but keep a refreshed session', async (kind) => {
    const fetch = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(expired())
      .mockResolvedValueOnce(Response.json({ result: true, message: '' }));
    const logout = vi.fn<() => void>();
    api.setOnAuthFailure(logout);

    await expect(api[kind]('test', options)).rejects.toThrow('Request failed with status 401');
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([`${api.colibriBaseURL}/test`, `${api.baseURL}session/validate`]);
    expect(logout).not.toHaveBeenCalled();
    expect(window.location.href).toBe('http://localhost:3000/');
  });

  it('should end the session if core also rejects the cookie after Colibri reports expiry', async () => {
    const fetch = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(expired())
      .mockResolvedValueOnce(new Response(null, { status: HTTPStatus.UNAUTHORIZED }));
    const logout = vi.fn<() => void>();
    api.setOnAuthFailure(logout);

    await expect(api.post('test', {}, options)).rejects.toThrow('Request failed with status 401');
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(fetch.mock.calls[1]?.[0]).toBe(`${api.baseURL}session/validate`);
    expect(logout).toHaveBeenCalledOnce();
    expect(window.location.href).toBe('/#/');
  });

  it('should never end a new session when validation of an older request finishes', async () => {
    const fetch = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(expired())
      .mockImplementationOnce(async () => {
        beginSession();
        return new Response(null, { status: HTTPStatus.UNAUTHORIZED });
      });
    const logout = vi.fn<() => void>();
    api.setOnAuthFailure(logout);

    await expect(api.get('test', { ...options, skipQueue: true })).rejects.toThrow('Request failed with status 401');
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(logout).not.toHaveBeenCalled();
    expect(window.location.href).toBe('http://localhost:3000/');
  });
});
