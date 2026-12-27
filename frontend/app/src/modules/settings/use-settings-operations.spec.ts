import type { UserSettingsModel } from '@/modules/settings/types/user-settings';
import { assert } from '@rotki/common';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ref } from 'vue';
import { Currency, CURRENCY_USD } from '@/modules/assets/amount-display/currencies';
import { Module } from '@/modules/core/common/modules';
import { defaultAccountingSettings, defaultGeneralSettings } from '@/modules/settings/factories';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { getDefaultFrontendSettings } from '@/modules/settings/types/frontend-settings';
import '@test/i18n';

const mockSetSettings = vi.fn();
const mockNotifyError = vi.fn<(title: string, message: string) => void>();
const mockAddQueriedAddress = vi.fn();

vi.mock('@/modules/settings/api/use-settings-api', () => ({
  useSettingsApi: vi.fn(() => ({
    setSettings: mockSetSettings,
  })),
}));

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  getErrorMessage: vi.fn((e: unknown): string => (e instanceof Error ? e.message : String(e))),
  useNotifications: vi.fn(() => ({
    notifyError: mockNotifyError,
  })),
}));

vi.mock('@/modules/accounts/use-queried-address-operations', () => ({
  useQueriedAddressOperations: vi.fn(() => ({
    addQueriedAddress: mockAddQueriedAddress,
  })),
}));

vi.mock('@/modules/session/use-items-per-page', () => ({
  useItemsPerPage: vi.fn(() => ref<number>(10)),
}));

vi.mock('@/modules/core/common/logging/logging', () => ({
  logger: {
    debug: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
  },
}));

function createSettingsResponse(overrides?: Partial<UserSettingsModel>): UserSettingsModel {
  const mainCurrency = new Currency('US Dollar', CURRENCY_USD, '$');
  return {
    accounting: defaultAccountingSettings(),
    data: { lastBalanceSave: 0, lastDataUploadTs: 0, lastWriteTs: 0, version: 0 },
    general: defaultGeneralSettings(mainCurrency),
    other: {
      frontendSettings: getDefaultFrontendSettings(),
      havePremium: false,
      premiumShouldSync: false,
    },
    ...overrides,
  };
}

describe('useSettingsOperations', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  async function importModule(): Promise<typeof import('./use-settings-operations')> {
    return import('./use-settings-operations');
  }

  describe('update', () => {
    it.each([false, true])('should preserve a confirmed annual close preference of %s when an older write returns', async (enabled) => {
      const repo = useSettingsRepo();
      const { useSettingsOperations } = await importModule();
      const other = useSettingsOperations();
      const settings = useSettingsOperations();
      repo.updateAccounting({ ...repo.accounting, annualCloseEnabled: !enabled });
      let finish!: (response: UserSettingsModel) => void;
      const stale = createSettingsResponse({
        accounting: { ...repo.accounting, walletBasedCostTracking: true },
      });
      mockSetSettings.mockReturnValueOnce(new Promise<UserSettingsModel>((resolve) => {
        finish = resolve;
      }));
      const earlier = other.update({ walletBasedCostTracking: true });
      mockSetSettings.mockResolvedValueOnce(createSettingsResponse({
        accounting: { ...repo.accounting, annualCloseEnabled: enabled },
      }));
      expect(await settings.update({ annualCloseEnabled: enabled })).toEqual({ message: '', success: true });
      expect(repo.accounting.annualCloseEnabled).toBe(enabled);
      finish(stale);
      expect((await earlier).success).toBe(true);
      expect(repo.accounting.annualCloseEnabled).toBe(enabled);
      expect(repo.accounting.walletBasedCostTracking).toBe(true);
    });

    it('should retain intervening general and accounting changes while saving the opt-in', async () => {
      const repo = useSettingsRepo();
      const { useSettingsOperations } = await importModule();
      const { update } = useSettingsOperations();
      const delayed = createSettingsResponse({ accounting: { ...repo.accounting, annualCloseEnabled: true } });
      mockSetSettings.mockResolvedValueOnce(delayed);
      const pending = update({ annualCloseEnabled: true });
      repo.updateGeneral({ ...repo.general, uiFloatingPrecision: 6 });
      repo.updateAccounting({ ...repo.accounting, walletBasedCostTracking: true });
      expect((await pending).success).toBe(true);
      expect(repo.accounting.annualCloseEnabled).toBe(true);
      expect(repo.accounting.walletBasedCostTracking).toBe(true);
      expect(repo.general.uiFloatingPrecision).toBe(6);
    });

    it('should update settings successfully', async () => {
      const response = createSettingsResponse();
      mockSetSettings.mockResolvedValue(response);

      const { useSettingsOperations } = await importModule();
      const { update } = useSettingsOperations();
      const result = await update({ uiFloatingPrecision: 2 });

      expect(result.success).toBe(true);
      expect(mockSetSettings).toHaveBeenCalledWith({ uiFloatingPrecision: 2 });
    });

    it('should return error message on failure', async () => {
      mockSetSettings.mockRejectedValue(new Error('settings error'));

      const { useSettingsOperations } = await importModule();
      const { update } = useSettingsOperations();
      const result = await update({ uiFloatingPrecision: 2 });

      expect(result.success).toBe(false);
      assert(!result.success);
      expect(result.message).toBe('settings error');
    });
  });

  describe('applyFrontendSettingLocal', () => {
    it('should patch the frontend store without calling the API', async () => {
      const frontendStore = useSettingsRepo();
      const initial = frontendStore.frontend.scrambleMultiplier;

      const { useSettingsOperations } = await importModule();
      const { applyFrontendSettingLocal } = useSettingsOperations();
      applyFrontendSettingLocal({ scrambleMultiplier: 42 });

      expect(frontendStore.frontend.scrambleMultiplier).toBe(42);
      expect(frontendStore.frontend.scrambleMultiplier).not.toBe(initial);
      expect(mockSetSettings).not.toHaveBeenCalled();
    });

    it('should merge with existing settings', async () => {
      const frontendStore = useSettingsRepo();
      const before = frontendStore.frontend;

      const { useSettingsOperations } = await importModule();
      const { applyFrontendSettingLocal } = useSettingsOperations();
      applyFrontendSettingLocal({ scrambleMultiplier: 7 });

      const after = frontendStore.frontend;
      expect(after.scrambleMultiplier).toBe(7);
      expect(after.selectedTheme).toBe(before.selectedTheme);
      expect(after.privacyMode).toBe(before.privacyMode);
    });
  });

  describe('enableModule', () => {
    it('should enable module and add queried addresses', async () => {
      const response = createSettingsResponse();
      mockSetSettings.mockResolvedValue(response);
      mockAddQueriedAddress.mockResolvedValue(ok(undefined));

      const { useSettingsOperations } = await importModule();
      const { enableModule } = useSettingsOperations();
      await enableModule({
        enable: [Module.MAKERDAO_DSR],
        addresses: ['0x52bc44d5378309EE2abF1539BF71dE1b7d7bE3b5'],
      });

      expect(mockSetSettings).toHaveBeenCalledWith({
        activeModules: [Module.MAKERDAO_DSR],
      });
      expect(mockAddQueriedAddress).toHaveBeenCalledWith({
        address: '0x52bc44d5378309EE2abF1539BF71dE1b7d7bE3b5',
        module: Module.MAKERDAO_DSR,
      });
    });

    it('should toast an address the module could not be enabled for', async () => {
      mockSetSettings.mockResolvedValue(createSettingsResponse());
      mockAddQueriedAddress.mockResolvedValue(err(new Error('not tracked')));

      const { useSettingsOperations } = await importModule();
      await useSettingsOperations().enableModule({
        enable: [Module.MAKERDAO_DSR],
        addresses: ['0x52bc44d5378309EE2abF1539BF71dE1b7d7bE3b5'],
      });

      expect(mockNotifyError).toHaveBeenCalledExactlyOnceWith(
        'actions.session.add_queriable_address.error.message',
        'not tracked',
      );
    });

    it('should merge with existing active modules without duplicates', async () => {
      const generalStore = useSettingsRepo();
      generalStore.updateGeneral({
        ...generalStore.general,
        activeModules: [Module.MAKERDAO_DSR],
      });

      const response = createSettingsResponse();
      mockSetSettings.mockResolvedValue(response);
      mockAddQueriedAddress.mockResolvedValue(ok(undefined));

      const { useSettingsOperations } = await importModule();
      const { enableModule } = useSettingsOperations();
      await enableModule({
        enable: [Module.MAKERDAO_DSR, Module.UNISWAP],
        addresses: ['0x52bc44d5378309EE2abF1539BF71dE1b7d7bE3b5'],
      });

      const calledModules = mockSetSettings.mock.calls[0][0].activeModules;
      expect(calledModules).toContain(Module.MAKERDAO_DSR);
      expect(calledModules).toContain(Module.UNISWAP);
      expect(calledModules.filter((m: Module) => m === Module.MAKERDAO_DSR)).toHaveLength(1);
    });
  });
});
