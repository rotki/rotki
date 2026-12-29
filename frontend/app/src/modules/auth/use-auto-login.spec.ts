import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia, storeToRefs } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { type EffectScope, effectScope, nextTick } from 'vue';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import { useMainStore } from '@/modules/core/common/use-main-store';
import { createAutoLogin } from './use-auto-login';

const { navigateToUserLogin, reconcileSession } = vi.hoisted(() => ({
  navigateToUserLogin: vi.fn<() => Promise<void>>(),
  reconcileSession: vi.fn<(lastLogin: string) => Promise<boolean>>(),
}));

vi.mock('@/modules/auth/renderer-session', () => ({ reconcileSession }));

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
  useUnlockFlowController: vi.fn(() => ({ startAuto, state: controllerStateRef })),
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
    reconcileSession.mockResolvedValue(false);
    startAuto.mockReset().mockResolvedValue(undefined);
    resetSessionBackend.mockReset().mockResolvedValue(undefined);
    set(lastLoginRef, '');
    set(controllerStateRef, { kind: 'idle' });
    scope = effectScope();
  });

  afterEach(() => {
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

    expect(reconcileSession).toHaveBeenCalledWith('alice');
    expect(navigateToUserLogin).toHaveBeenCalledOnce();
    expect(startAuto).not.toHaveBeenCalled();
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

    expect(reconcileSession).toHaveBeenCalledExactlyOnceWith('alice');
    expect(startAuto).toHaveBeenCalledOnce();
    expect(rendererRecovered).not.toHaveBeenCalled();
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
