import type { ActionStatus } from '@/modules/core/common/action';
import type { Module } from '@/modules/core/common/modules';
import type { FrontendSettingsPayload } from '@/modules/settings/types/frontend-settings';
import type { SettingsUpdate } from '@/modules/settings/types/user-settings';
import { set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { isErr } from 'plainfp/result';
import { useI18n } from 'vue-i18n';
import { useQueriedAddressOperations } from '@/modules/accounts/use-queried-address-operations';
import { ApiValidationError } from '@/modules/core/api/types/errors';
import { objectKeys } from '@/modules/core/common/data/array';
import { uniqueStrings } from '@/modules/core/common/data/data';
import { logger } from '@/modules/core/common/logging/logging';
import { getErrorMessage, useNotifications } from '@/modules/core/notifications/use-notifications';
import { usePremiumStore } from '@/modules/premium/use-premium-store';
import { useSettingsApi } from '@/modules/settings/api/use-settings-api';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { useFrontendSettingsWriter } from '@/modules/settings/use-frontend-settings-writer';
import { useItemsPerPageWriter } from '@/modules/settings/use-items-per-page-writer';

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * A PUT returns a full snapshot. If another save landed while this request was in flight,
 * applying its unrelated fields could undo a confirmed change such as an opt-out.
 */
function confirmedSettings<T extends object>(before: T, current: T, response: T, payload: SettingsUpdate): T {
  if (before === current)
    return response;

  const merged = { ...current };
  for (const key of objectKeys(response)) {
    if (Object.hasOwn(payload, key))
      merged[key] = response[key];
  }
  return merged;
}

function extractSettingsFieldError(errors: Record<string, string | string[]>, key: string): string | undefined {
  const settingsValue: unknown = errors.settings;
  if (!isRecord(settingsValue) || !(key in settingsValue))
    return undefined;

  const value = settingsValue[key];
  if (typeof value === 'string')
    return value;
  if (Array.isArray(value))
    return value.join(', ');
  return undefined;
}

interface UseSettingsOperationsReturn {
  applyFrontendSettingLocal: (payload: FrontendSettingsPayload) => void;
  enableModule: (payload: { readonly enable: Module[]; readonly addresses: string[] }) => Promise<void>;
  update: (update: SettingsUpdate) => Promise<ActionStatus>;
  updateFrontendSetting: (payload: FrontendSettingsPayload) => Promise<ActionStatus>;
}

export function useSettingsOperations(): UseSettingsOperationsReturn {
  const { addQueriedAddress } = useQueriedAddressOperations();
  const repo = useSettingsRepo();
  const { notifyError } = useNotifications();
  const { t } = useI18n({ useScope: 'global' });
  const { premium, premiumSync } = storeToRefs(usePremiumStore());

  const api = useSettingsApi();
  const { updateFrontendSetting } = useFrontendSettingsWriter();

  function handleErrors(error: unknown, keys: string[]): string {
    if (!(error instanceof ApiValidationError)) {
      return getErrorMessage(error);
    }

    if (keys.length === 1) {
      const fieldError = extractSettingsFieldError(error.errors, keys[0]);
      if (fieldError)
        return fieldError;
    }

    return getErrorMessage(error);
  }

  const update = async (payload: SettingsUpdate): Promise<ActionStatus> => {
    const { accounting: previousAccounting, general: previousGeneral } = repo;
    let success = false;
    let message = '';
    try {
      const {
        accounting,
        general,
        other: { havePremium, premiumShouldSync },
      } = await api.setSettings(payload);
      set(premium, havePremium);
      set(premiumSync, premiumShouldSync);
      repo.updateGeneral(confirmedSettings(previousGeneral, repo.general, general, payload));
      repo.updateAccounting(confirmedSettings(previousAccounting, repo.accounting, accounting, payload));
      success = true;
    }
    catch (error: unknown) {
      logger.error(error);
      message = handleErrors(error, Object.keys(payload));
    }
    return {
      message,
      success,
    };
  };

  const enableModule = async (payload: { readonly enable: Module[]; readonly addresses: string[] }): Promise<void> => {
    const activeModules = repo.general.activeModules;
    const modules: Module[] = [...activeModules, ...payload.enable].filter(uniqueStrings);

    await update({ activeModules: modules });

    for (const module of payload.enable) {
      for (const address of payload.addresses) {
        const result = await addQueriedAddress({ address, module });
        if (isErr(result))
          notifyError(t('actions.session.add_queriable_address.error.message'), getErrorMessage(result.error));
      }
    }
  };

  function applyFrontendSettingLocal(payload: FrontendSettingsPayload): void {
    repo.updateFrontend(payload);
  }

  useItemsPerPageWriter();

  return {
    applyFrontendSettingLocal,
    enableModule,
    update,
    updateFrontendSetting,
  };
}
