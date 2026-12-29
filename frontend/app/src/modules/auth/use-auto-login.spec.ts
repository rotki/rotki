import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia, storeToRefs } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { type EffectScope, effectScope, nextTick } from 'vue';
import { setIdleExpiry } from '@/modules/auth/renderer-session';
import { useLogout } from '@/modules/auth/use-logout';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import { useMainStore } from '@/modules/core/common/use-main-store';
import { createAutoLogin } from './use-auto-login';

const { navigateToUserLogin, reconcileSession, resetFlow, resetMcpSession } = vi.hoisted(() => ({
  resetFlow: vi.fn<() => void>(),
  resetMcpSession: vi.fn<() => Promise<void>>(),
  navigateToUserLogin: vi.fn<() => Promise<void>>(),
  reconcileSession: vi.fn<(lastLogin: string, failedResume: boolean) => Promise<boolean>>(),
}));

vi.mock('@/modules/auth/renderer-session', async importOriginal => ({
  ...await importOriginal<typeof import('@/modules/auth/renderer-session')>(),
  reconcileSession,
}));

vi.mock('@/modules/auth/use-users-api', () => ({
  useUsersApi: (): object => ({ logout: vi.fn().mockResolvedValue(true) }),
}));

vi.mock('@/modules/session/use-session-sync', () => ({
  useSync: (): object => ({ waitForDownload: vi.fn() }),
}));

vi.mock('@/modules/wallet/use-wallet-store', () => ({
  disconnectWalletIfActive: vi.fn(),
}));

vi.mock('@/modules/shell/layout/use-navigation', () => ({
  useAppNavigation: (): object => ({ navigateToUserLogin }),
}));

const { checkIfPasswordConfirmationNeeded, confirmPassword, controllerStateRef, lastLoginRef, needsPasswordConfirmationRef, resetSessionBackend, startAuto } = await vi.hoisted(async () => {
  const { ref: vueRef } = await import('vue');
  return {
    checkIfPasswordConfirmationNeeded: vi.fn(),
    confirmPassword: vi.fn(),
    controllerStateRef: vueRef({ kind: 'idle' }),
    lastLoginRef: vueRef(''),
    needsPasswordConfirmationRef: vueRef(false),
    resetSessionBackend: vi.fn().mockResolvedValue(undefined),
    startAuto: vi.fn().mockResolvedValue(undefined),
  };
});

vi.mock('@/modules/auth/account-management', () => ({ lastLogin: lastLoginRef }));

vi.mock('@/modules/auth/unlock-flow/use-unlock-flow-controller', () => ({
  useUnlockFlowController: vi.fn(() => ({ reset: resetFlow, startAuto, state: controllerStateRef })),
}));

vi.mock('@/modules/auth/use-password-confirmation', () => ({
  usePasswordConfirmation: vi.fn(() => ({
    checkIfPasswordConfirmationNeeded,
    confirmPassword,
    needsPasswordConfirmation: needsPasswordConfirmationRef,
  })),
}));

vi.mock('@/modules/shell/app/use-backend-management', () => ({
  useBackendManagement: vi.fn(() => ({ resetSessionBackend })),
}));

function connect(value: boolean): void {
  set(storeToRefs(useMainStore()).connected, value);
}

describe('createAutoLogin', () => {
  let scope: EffectScope;

  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    reconcileSession.mockReset().mockResolvedValue(false);
    startAuto.mockReset().mockResolvedValue(undefined);
    resetSessionBackend.mockReset().mockResolvedValue(undefined);
    set(lastLoginRef, '');
    set(controllerStateRef, { kind: 'idle' });
    scope = effectScope();
  });

  afterEach(() => {
    vi.useRealTimers();
    sessionStorage.clear();
    vi.unstubAllGlobals();
    scope.stop();
  });

  it('should resume the session when the backend connects and a profile is saved', async () => {
    set(lastLoginRef, 'alice');
    const autoLogin = scope.run(() => createAutoLogin());

    connect(true);
    await flushPromises();

    expect(resetSessionBackend).toHaveBeenCalled();
    expect(startAuto).toHaveBeenCalledTimes(1);
    expect(get(autoLogin!.autolog)).toBe(false);
  });

  it('should not unlock again when created while already logged in, as the logged-in layout does', async () => {
    set(lastLoginRef, 'alice');
    set(storeToRefs(useSessionAuthStore()).logged, true);
    connect(true);

    scope.run(() => createAutoLogin());
    await flushPromises();

    expect(resetSessionBackend).not.toHaveBeenCalled();
    expect(startAuto).not.toHaveBeenCalled();
  });

  it('should not unlock when a login lands while the backend reset is pending', async () => {
    set(lastLoginRef, 'alice');
    resetSessionBackend.mockImplementation(async () => {
      set(storeToRefs(useSessionAuthStore()).logged, true);
    });

    scope.run(() => createAutoLogin());
    connect(true);
    await flushPromises();

    expect(resetSessionBackend).toHaveBeenCalledOnce();
    expect(startAuto).not.toHaveBeenCalled();
  });

  it('should raise the loader before the backend reset, so the login form never flashes', async () => {
    set(lastLoginRef, 'alice');
    const autoLogin = scope.run(() => createAutoLogin());
    let loaderDuringReset: boolean | undefined;
    let loaderDuringStart: boolean | undefined;
    resetSessionBackend.mockImplementation(async () => {
      loaderDuringReset = get(autoLogin!.autolog);
    });
    startAuto.mockImplementation(async () => {
      loaderDuringStart = get(autoLogin!.autolog);
      set(controllerStateRef, { kind: 'ready' });
    });

    connect(true);
    await flushPromises();

    expect(loaderDuringReset).toBe(true);
    expect(loaderDuringStart).toBe(true);
  });

  it('should keep the loader up on a successful auto-unlock while navigation is pending', async () => {
    set(lastLoginRef, 'alice');
    startAuto.mockImplementation(async () => set(controllerStateRef, { kind: 'ready' }));
    const autoLogin = scope.run(() => createAutoLogin());

    connect(true);
    await flushPromises();

    expect(get(autoLogin!.autolog)).toBe(true);
  });

  it('should not resume when there is no saved profile', async () => {
    scope.run(() => createAutoLogin());

    connect(true);
    await flushPromises();

    expect(resetSessionBackend).toHaveBeenCalled();
    expect(startAuto).not.toHaveBeenCalled();
  });

  it('should acknowledge recovery on the login screen without a saved profile', async () => {
    const rendererRecovered = vi.fn<() => void>();
    vi.stubGlobal('interop', { isRecovering: () => true, rendererRecovered });
    scope.run(() => createAutoLogin());

    connect(true);
    await flushPromises();

    expect(rendererRecovered).toHaveBeenCalledOnce();
    expect(startAuto).not.toHaveBeenCalled();
  });

  it('should return to login without probing the previous account after completing an interrupted logout', async () => {
    const rendererRecovered = vi.fn<() => void>();
    vi.stubGlobal('interop', { isRecovering: () => true, rendererRecovered });
    set(lastLoginRef, 'alice');
    reconcileSession.mockResolvedValueOnce(true);
    const autoLogin = scope.run(() => createAutoLogin());

    connect(true);
    await flushPromises();

    expect(reconcileSession).toHaveBeenCalledWith('alice', false);
    expect(navigateToUserLogin).toHaveBeenCalledOnce();
    expect(startAuto).not.toHaveBeenCalled();
    expect(get(autoLogin!.autolog)).toBe(false);
    expect(rendererRecovered).toHaveBeenCalledOnce();
  });

  it('should forget the password at the idle deadline even before the backend connects', async () => {
    vi.useFakeTimers();
    const clearPassword = vi.fn<() => Promise<void>>();
    vi.stubGlobal('interop', { clearPassword, isRecovering: () => true });
    setIdleExpiry(Date.now() + 500);
    scope.run(() => createAutoLogin());

    await vi.advanceTimersByTimeAsync(499);
    expect(clearPassword).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(clearPassword).toHaveBeenCalledOnce();
    expect(startAuto).not.toHaveBeenCalled();
  });

  it('should finish locking a profile that expires during a failed resume before acknowledging recovery', async () => {
    const rendererRecovered = vi.fn<() => void>();
    vi.stubGlobal('interop', { isRecovering: () => true, rendererRecovered });
    set(lastLoginRef, 'alice');
    let completeLogout = (): void => {};
    reconcileSession.mockResolvedValueOnce(false).mockReturnValueOnce(new Promise<boolean>((resolve) => {
      completeLogout = (): void => resolve(true);
    }));
    startAuto.mockImplementationOnce(async () => {
      setIdleExpiry(Date.now());
      set(controllerStateRef, { kind: 'error' });
    });
    const autoLogin = scope.run(() => createAutoLogin());
    connect(true);
    await flushPromises();

    expect(reconcileSession).toHaveBeenLastCalledWith('alice', true);
    expect(get(autoLogin!.autolog)).toBe(true);
    expect(rendererRecovered).not.toHaveBeenCalled();
    completeLogout();
    await flushPromises();
    expect(resetFlow).toHaveBeenCalledOnce();
    expect(navigateToUserLogin).toHaveBeenCalledOnce();
    expect(get(autoLogin!.autolog)).toBe(false);
    expect(rendererRecovered).toHaveBeenCalledOnce();
  });

  it('should leave recovery armed until the authenticated layout mounts', async () => {
    const rendererRecovered = vi.fn<() => void>();
    vi.stubGlobal('interop', { isRecovering: () => true, rendererRecovered });
    let resolveProbe: () => void = () => {};
    startAuto.mockReturnValue(new Promise<void>((resolve) => {
      resolveProbe = resolve;
    }));
    set(lastLoginRef, 'alice');
    scope.run(() => createAutoLogin());

    connect(true);
    await flushPromises();
    expect(startAuto).toHaveBeenCalledOnce();
    expect(rendererRecovered).not.toHaveBeenCalled();

    set(controllerStateRef, { kind: 'ready' });
    resolveProbe();
    await flushPromises();
    expect(rendererRecovered).not.toHaveBeenCalled();
  });

  it('should not reconcile the new unlock when an asset update restarts the backend during recovery', async () => {
    const rendererRecovered = vi.fn<() => void>();
    vi.stubGlobal('interop', { isRecovering: () => true, rendererRecovered });
    set(lastLoginRef, 'alice');
    startAuto.mockImplementationOnce(async () => {
      connect(false);
      await nextTick();
      set(controllerStateRef, { kind: 'unlocking' });
      connect(true);
      await nextTick();
      set(controllerStateRef, { kind: 'ready' });
    });
    scope.run(() => createAutoLogin());

    connect(true);
    await flushPromises();

    expect(reconcileSession).toHaveBeenCalledExactlyOnceWith('alice', false);
    expect(startAuto).toHaveBeenCalledOnce();
    expect(rendererRecovered).not.toHaveBeenCalled();
  });

  it('should return to a usable login form when the idle deadline passes while resuming', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const rendererRecovered = vi.fn<() => void>();
    vi.stubGlobal('interop', { isRecovering: () => true, notifyUserLogout: vi.fn(), rendererRecovered, resetMcpSession, updateTray: vi.fn() });
    set(lastLoginRef, 'alice');
    const { logout } = useLogout();
    let finishReset = (): void => {};
    resetMcpSession.mockReturnValueOnce(new Promise<void>((resolve) => {
      finishReset = resolve;
    }));
    startAuto.mockImplementationOnce(async () => {
      useSessionAuthStore().logged = true;
      set(controllerStateRef, { kind: 'ready' });
    });
    const autoLogin = scope.run(() => createAutoLogin());
    connect(true);
    await flushPromises();

    const pending = logout(true, { forgetSavedPassword: true });
    await vi.runAllTimersAsync();
    expect(resetMcpSession).toHaveBeenCalledOnce();
    expect(get(autoLogin!.autolog)).toBe(true);
    expect(rendererRecovered).not.toHaveBeenCalled();

    finishReset();
    await pending;
    expect(resetFlow).toHaveBeenCalledOnce();
    expect(get(autoLogin!.autolog)).toBe(false);
    expect(rendererRecovered).toHaveBeenCalledOnce();
  });

  it('should ignore the disconnect transition', async () => {
    set(lastLoginRef, 'alice');
    scope.run(() => createAutoLogin());

    connect(true);
    await flushPromises();
    startAuto.mockClear();

    connect(false);
    await flushPromises();

    expect(startAuto).not.toHaveBeenCalled();
  });
});
