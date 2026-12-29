import type { ActionStatus } from '@/modules/core/common/action';
import { createEventHook, promiseTimeout } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { finishTransition, markLogout } from '@/modules/auth/renderer-session';
import { useRememberSettings } from '@/modules/auth/use-remember-settings';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import { useUsersApi } from '@/modules/auth/use-users-api';
import { api } from '@/modules/core/api/rotki-api';
import { logger } from '@/modules/core/common/logging/logging';
import { getErrorMessage, useNotifications } from '@/modules/core/notifications/use-notifications';
import { endSession, finishPendingWrites } from '@/modules/core/session/session-lifecycle';
import { useSync } from '@/modules/session/use-session-sync';
import { useInterop } from '@/modules/shell/app/use-electron-interop';
import { useAppNavigation } from '@/modules/shell/layout/use-navigation';
import { disconnectWalletIfActive } from '@/modules/wallet/use-wallet-store';

interface LogoutOptions {
  /**
   * Remove the password saved for auto-login from the OS keychain. Without it, the login screen
   * unlocks the profile again as soon as it mounts.
   */
  forgetSavedPassword?: boolean;
  navigate?: boolean;
  /**
   * Skip the backend logout call, for callers that have just restarted the
   * backend.
   *
   * A restart is already a logout: starling terminates core gracefully, and
   * core's SIGTERM path runs the very same `Rotkehlchen.logout()` the HTTP
   * endpoint would, so the user DB is settled either way. Calling it afterwards
   * would only reach a backend with nobody logged in, which answers 409 and
   * surfaces a spurious "Logout failed" to the user.
   */
  skipBackendCall?: boolean;
}

interface UseLogoutReturn {
  logout: (navigate?: boolean, options?: LogoutOptions) => Promise<void>;
  /** Logs out the session another client holds; a failure is returned for the login form to name. */
  logoutRemoteSession: () => Promise<ActionStatus>;
}

/** Long enough for the components to leave the DOM and the loading overlay to take over. */
const DOM_TEARDOWN_MS = 1500;

/** A logout reports its failures after its session ended, to the logged-out screen. */
const SESSIONLESS = { sessionless: true } as const;

/**
 * Drops every request still queued or in flight, sessionless ones included.
 *
 * @remarks
 * The first thing a remote-session logout does. This tab holds no session then, so ending one
 * would cancel nothing.
 */
function cancelInFlightRequests(): void {
  api.cancelAllQueued();
  api.cancel();
}

/** The logout in progress, so a second call joins it instead of tearing the session down twice. */
let activeLogout: Promise<void> | undefined;

const logoutCompleted = createEventHook<void>();

export const onLogoutCompleted = logoutCompleted.on;

export function useLogout(): UseLogoutReturn {
  const { navigateToUserLogin } = useAppNavigation();
  const { logged, username } = storeToRefs(useSessionAuthStore());
  const { showErrorMessage } = useNotifications();
  const { clearPassword, isPackaged, notifyUserLogout, resetMcpSession, resetTray } = useInterop();
  const { loggedUsers: getLoggedUsers, logout: callLogout } = useUsersApi();
  const { savedRememberPassword } = useRememberSettings();
  const { waitForDownload } = useSync();

  /**
   * Tears the wallet bridge down, main process first.
   *
   * @remarks
   * Electron has to be told before the renderer disconnects, or it is left holding bridge
   * connections for a session that no longer exists.
   */
  const closeWalletBridge = async (): Promise<void> => {
    notifyUserLogout();
    await disconnectWalletIfActive();
  };

  /**
   * Ends the session, then tears the logged-in state down and logs the user out of the backend.
   *
   * @remarks
   * A premium database restore that is replacing the user database is let finish, and the writes
   * still persisting the user's input are waited for; the session ends before anything else awaits.
   * The backend keeps serving this user until the logout call lands, so anything still running for
   * the session must already be refused by then.
   */
  const performLogout = async (navigate: boolean, options: LogoutOptions): Promise<void> => {
    const forgetPassword = !!options.forgetSavedPassword && isPackaged && !!get(savedRememberPassword);
    markLogout(get(username), forgetPassword);
    await Promise.all([waitForDownload(), forgetPassword ? clearPassword() : undefined]);
    await finishPendingWrites();
    endSession();

    await closeWalletBridge();

    set(logged, false);
    const user = get(username); // save the username, after the await below, it is reset
    await promiseTimeout(DOM_TEARDOWN_MS);
    resetTray();

    let completed = false;
    try {
      if (!options.skipBackendCall)
        await callLogout(user);
      completed = true;
    }
    catch (error: unknown) {
      logger.error(error);
      showErrorMessage('Logout failed', getErrorMessage(error), SESSIONLESS);
    }

    try {
      await resetMcpSession();
      if (completed)
        finishTransition();
    }
    catch (error: unknown) {
      completed = false;
      logger.error(error);
      showErrorMessage('MCP logout failed', getErrorMessage(error), SESSIONLESS);
    }

    if (navigate) {
      await navigateToUserLogin();
      if (completed)
        await logoutCompleted.trigger();
    }
  };

  const logout = async (navigate: boolean = true, options: LogoutOptions = {}): Promise<void> => {
    if (activeLogout)
      return activeLogout;

    const logoutPromise = performLogout(navigate, options).finally(() => {
      if (activeLogout === logoutPromise)
        activeLogout = undefined;
    });
    activeLogout = logoutPromise;
    return logoutPromise;
  };

  const logoutRemoteSession = async (): Promise<ActionStatus> => {
    cancelInFlightRequests();

    try {
      await disconnectWalletIfActive();
      const loggedUsers = await getLoggedUsers();
      for (const user of loggedUsers)
        await callLogout(user);
      await resetMcpSession();

      return { success: true };
    }
    catch (error: unknown) {
      return { message: getErrorMessage(error), success: false };
    }
  };

  return {
    logout,
    logoutRemoteSession,
  };
}
