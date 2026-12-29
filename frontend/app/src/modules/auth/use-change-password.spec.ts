import { flushPromises } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { markLogout, reconcileSession } from '@/modules/auth/renderer-session';
import { useChangePassword } from '@/modules/auth/use-change-password';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';

const spies = vi.hoisted(() => ({
  changeUserPassword: vi.fn<(username: string, current: string, next: string) => Promise<boolean>>(),
  checkIfLogged: vi.fn<(name: string) => Promise<boolean>>(),
  logout: vi.fn<(name: string) => Promise<boolean>>(),
  clearPassword: vi.fn<() => Promise<void>>(),
  colibriLogin: vi.fn<(payload: object) => Promise<void>>(),
  colibriLogout: vi.fn<() => Promise<void>>(),
}));

vi.mock('@/modules/auth/use-users-api', () => ({
  useUsersApi: (): object => spies,
}));

vi.mock('@/modules/shell/app/use-electron-interop', () => ({
  useInterop: (): object => ({
    clearPassword: spies.clearPassword,
    isPackaged: !!window.interop,
    notifyUserLogout: vi.fn(),
    resetMcpSession: vi.fn(),
    resetTray: vi.fn(),
  }),
}));

const PAYLOAD = { currentPassword: 'old', newPassword: 'new' };

describe('useChangePassword', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    spies.colibriLogin.mockResolvedValue(undefined);
    spies.colibriLogout.mockResolvedValue(undefined);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    sessionStorage.clear();
  });

  it('should lock the rekeyed profile on recovery until Colibri reopens and the saved password is cleared', async () => {
    vi.stubGlobal('interop', {});
    useSessionAuthStore().username = 'alice';
    spies.changeUserPassword.mockResolvedValue(true);
    spies.checkIfLogged.mockResolvedValue(true);
    let reopen = (): void => {};
    let clear = (): void => {};
    spies.colibriLogin.mockReturnValueOnce(new Promise<void>((resolve) => {
      reopen = resolve;
    }));
    spies.clearPassword.mockReturnValueOnce(new Promise<void>((resolve) => {
      clear = resolve;
    }));

    const change = useChangePassword().changePassword(PAYLOAD);
    await flushPromises();
    expect(spies.colibriLogin).toHaveBeenCalledWith({ username: 'alice', password: 'new' });
    const interrupted = sessionStorage.getItem('rotki.session-transition');
    expect(JSON.parse(interrupted ?? 'null')).toEqual({ kind: 'password', username: 'alice' });

    reopen();
    await flushPromises();
    expect(spies.clearPassword).toHaveBeenCalledOnce();
    expect(sessionStorage.getItem('rotki.session-transition')).toBe(interrupted);
    clear();
    expect(await change).toEqual({ success: true });
    expect(await reconcileSession('alice')).toBe(false);

    sessionStorage.setItem('rotki.session-transition', interrupted ?? '');
    expect(await reconcileSession('bob')).toBe(true);
    expect(spies.clearPassword).toHaveBeenCalledTimes(2);
    expect(spies.logout).toHaveBeenCalledExactlyOnceWith('alice');
  });

  it('should preserve a logout that starts while Colibri reopens', async () => {
    vi.stubGlobal('interop', {});
    spies.changeUserPassword.mockResolvedValue(true);
    spies.colibriLogin.mockImplementationOnce(async () => markLogout('alice', true));

    await useChangePassword().changePassword(PAYLOAD);
    expect(JSON.parse(sessionStorage.getItem('rotki.session-transition') ?? 'null')).toEqual({ kind: 'lock', username: 'alice' });
  });

  it('should report a change that went through, re-authenticating colibri with the new password', async () => {
    spies.changeUserPassword.mockResolvedValue(true);

    const status = await useChangePassword().changePassword(PAYLOAD);
    await flushPromises();

    expect(status).toEqual({ success: true });
    expect(spies.colibriLogin).toHaveBeenCalledWith(expect.objectContaining({ password: 'new' }));
  });

  it('should hand a change the backend refused back with a reason, not as a success', async () => {
    spies.changeUserPassword.mockResolvedValue(false);

    const status = await useChangePassword().changePassword(PAYLOAD);

    expect(status).toEqual({ message: 'common.change_not_applied', success: false });
    expect(spies.colibriLogin).not.toHaveBeenCalled();
  });

  it('should hand a change that threw back with the backend message', async () => {
    vi.stubGlobal('interop', {});
    spies.changeUserPassword.mockRejectedValue(new Error('wrong password'));

    const status = await useChangePassword().changePassword(PAYLOAD);

    expect(status).toEqual({ message: 'wrong password', success: false });
    expect(await reconcileSession('alice')).toBe(false);
  });
});
