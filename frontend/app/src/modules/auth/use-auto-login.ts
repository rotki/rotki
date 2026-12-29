import { startPromise } from '@shared/utils';
import { createSharedComposable } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { nextTick, readonly, type Ref, shallowRef, watch } from 'vue';
import { lastLogin } from '@/modules/auth/account-management';
import { idleExpired, reconcileSession, useRecoveryDeadline } from '@/modules/auth/renderer-session';
import { UnlockPhase } from '@/modules/auth/unlock-flow/use-unlock-flow';
import { useUnlockFlowController } from '@/modules/auth/unlock-flow/use-unlock-flow-controller';
import { onLogoutCompleted } from '@/modules/auth/use-logout';
import { usePasswordConfirmation } from '@/modules/auth/use-password-confirmation';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import { logger } from '@/modules/core/common/logging/logging';
import { useMainStore } from '@/modules/core/common/use-main-store';
import { isRendererRecovering } from '@/modules/shell/app/renderer-recovery';
import { useBackendManagement } from '@/modules/shell/app/use-backend-management';
import { useAppNavigation } from '@/modules/shell/layout/use-navigation';

interface UseAutoLoginReturn {
  autolog: Readonly<Ref<boolean>>;
  needsPasswordConfirmation: Ref<boolean>;
  confirmPassword: (password: string) => Promise<boolean>;
  checkIfPasswordConfirmationNeeded: (usernameToCheck: string) => Promise<void>;
  username: Ref<string>;
}

/**
 * Auto-unlock on backend (re)connection, the single trigger for it. When a saved profile
 * exists it kicks off `controller.startAuto()`, which resolves the stored credentials and
 * drives the ONE shared flow: the flow probes for a live session and either resumes it or
 * does a fresh login with the saved password. Post-unlock side-effects run in the
 * controller's `ready` handler, so this only starts the flow.
 *
 * Exposed as a shared singleton (see `useAutoLogin` below): `autolog` and the `connected`
 * watch MUST be shared so every consumer (UserHost, AppMessages) reads the same loading flag
 * and there is exactly one watcher. With a per-instance copy the "loser" of the `canStart`
 * race flips its own `autolog` back to false while the winner's flow is still running, so the
 * login form flashes instead of the loader.
 */
export function createAutoLogin(): UseAutoLoginReturn {
  const autolog = shallowRef<boolean>(false);

  const { navigateToUserLogin } = useAppNavigation();
  const controller = useUnlockFlowController();
  const { connected } = storeToRefs(useMainStore());
  const { logged, username } = storeToRefs(useSessionAuthStore());
  const { resetSessionBackend } = useBackendManagement();
  const { checkIfPasswordConfirmationNeeded, confirmPassword, needsPasswordConfirmation } = usePasswordConfirmation();
  useRecoveryDeadline();

  async function showForm(): Promise<void> {
    set(autolog, false);
    if (isRendererRecovering()) {
      await nextTick();
      window.interop?.rendererRecovered();
    }
  }

  /** Keep the loader and native timeout armed if the previous session could not be secured. */
  async function recoverProfile(failedResume = false): Promise<boolean> {
    try {
      const expired = idleExpired();
      if (!await reconcileSession(get(lastLogin) ?? '', failedResume))
        return true;

      if (expired)
        controller.reset();
      await navigateToUserLogin();
      await showForm();
      return false;
    }
    catch (error: unknown) {
      logger.error('Could not restore the profile', error);
      return false;
    }
  }

  /** A failed resume ends the local flow before the idle watcher can take over from recovery. */
  async function finishAutoLogin(): Promise<void> {
    const { kind } = get(controller.state);
    if (kind === UnlockPhase.ready)
      return;

    if (kind === UnlockPhase.error && isRendererRecovering() && !await recoverProfile(true))
      return;

    await showForm();
  }

  /**
   * Attempts to unlock the last profile as soon as the backend is reachable.
   *
   * @remarks
   * Watched immediately rather than on a false-to-true transition, so it still runs where the
   * backend connected before this was created, which is what the login screen mounting post-connect
   * does. With no saved profile there is nothing to unlock, so the loader is dropped and the login
   * form shown.
   *
   * Nothing to do while logged in, checked again after the backend reset. The shared instance is
   * disposed with the login layout and created again by the logged-in one, so this runs on every
   * login; an unlock started then would begin a second session and navigate a second time.
   *
   * During recovery an automatic asset update can restart the backend mid-unlock. The
   * reconnect must not reconcile the replacement renderer's own login as an interrupted one.
   *
   * @param isConnected - whether the backend is reachable
   */
  async function unlockLastProfile(isConnected: boolean): Promise<void> {
    if (!isConnected || get(logged) || (get(autolog) && isRendererRecovering()))
      return;

    set(autolog, true);

    await resetSessionBackend();

    if (isRendererRecovering() && !await recoverProfile())
      return;

    if (get(lastLogin) && !get(logged))
      await controller.startAuto();

    await finishAutoLogin();
  }

  // Idle expiry during resume can end the session before the authenticated layout mounts.
  onLogoutCompleted(() => {
    if (get(autolog) && isRendererRecovering()) {
      controller.reset();
      startPromise(showForm());
    }
  });

  watch(connected, unlockLastProfile, { immediate: true });

  return {
    autolog: readonly(autolog),
    checkIfPasswordConfirmationNeeded,
    confirmPassword,
    needsPasswordConfirmation,
    username,
  };
}

export const useAutoLogin = createSharedComposable(createAutoLogin);
