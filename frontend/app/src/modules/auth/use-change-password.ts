import type { ActionStatus } from '@/modules/core/common/action';
import type { ChangePasswordPayload } from '@/modules/session/types';
import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { useI18n } from 'vue-i18n';
import { markPasswordChange } from '@/modules/auth/renderer-session';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import { useUsersApi } from '@/modules/auth/use-users-api';
import { logger } from '@/modules/core/common/logging/logging';
import { getErrorMessage } from '@/modules/core/notifications/use-notifications';
import { useInterop } from '@/modules/shell/app/use-electron-interop';

interface UseChangePasswordReturn {
  /** Changes the password; reports nothing itself, the form naming the outcome. */
  changePassword: (payload: ChangePasswordPayload) => Promise<ActionStatus>;
}

export function useChangePassword(): UseChangePasswordReturn {
  const { username } = storeToRefs(useSessionAuthStore());
  const { changeUserPassword, colibriLogin, colibriLogout } = useUsersApi();
  const { clearPassword, isPackaged } = useInterop();
  const { t } = useI18n({ useScope: 'global' });

  const changePassword = async ({ currentPassword, newPassword }: ChangePasswordPayload): Promise<ActionStatus> => {
    const name = get(username);
    const finish = markPasswordChange(name);
    try {
      const success = await changeUserPassword(name, currentPassword, newPassword);
      if (!success) {
        finish();
        return { message: t('common.change_not_applied'), success };
      }
    }
    catch (error: unknown) {
      finish();
      return { message: getErrorMessage(error), success: false };
    }

    let reopened = false;
    try {
      await colibriLogout();
      await colibriLogin({ username: name, password: newPassword });
      reopened = true;
    }
    catch (error: unknown) {
      logger.error('Failed to re-authenticate with colibri after password change', error);
    }

    try {
      if (isPackaged)
        await clearPassword();
      if (reopened)
        finish();
    }
    catch (error: unknown) {
      logger.error('Failed to clear saved password after password change', error);
    }

    return { success: true };
  };

  return {
    changePassword,
  };
}
