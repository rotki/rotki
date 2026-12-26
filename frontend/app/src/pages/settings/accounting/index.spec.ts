import { flushPromises, shallowMount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { SettingsCategoryIds, SettingsHighlightIds } from '@/modules/settings/setting-highlight-ids';
import AccountingSettingsPage from '@/pages/settings/accounting/index.vue';

const { requestHighlight, route } = vi.hoisted(() => ({
  requestHighlight: vi.fn(),
  route: { hash: '' },
}));

vi.mock('vue-router', () => ({ useRoute: (): typeof route => route }));
vi.mock('@/modules/settings/use-settings-highlight', () => ({ useSettingsHighlight: vi.fn(() => ({ requestHighlight })) }));
vi.mock('@/modules/settings/accounting/rule/use-accounting-rules-table', () => ({
  useAccountingRulesTable: vi.fn(() => ({ refetch: vi.fn() })),
}));
vi.mock('@/modules/settings/accounting/rule/use-accounting-rule-editor', () => ({
  useAccountingRuleEditor: vi.fn(() => ({ actionDialog: { open: false }, applyRouteIntent: vi.fn() })),
}));
vi.mock('@/modules/settings/accounting/rule/use-accounting-rule-conflicts', () => ({
  useAccountingRuleConflicts: vi.fn(() => ({ checkConflicts: vi.fn() })),
}));
vi.mock('@/modules/settings/accounting/rule/use-accounting-rule-maintenance', () => ({
  useAccountingRuleMaintenance: vi.fn(() => ({})),
}));
vi.mock('@/modules/settings/accounting/rule/use-rule-events-link', () => ({
  useRuleEventsLink: vi.fn(() => ({})),
}));

describe('accounting settings links', () => {
  beforeEach(() => {
    requestHighlight.mockClear();
  });

  async function openSettings(hash: string): Promise<void> {
    route.hash = hash;
    shallowMount(AccountingSettingsPage, {
      global: { stubs: { AccountingRuleSetting: false, SettingsPage: { template: '<div><slot /></div>' } } },
    });
    expect(requestHighlight).not.toHaveBeenCalled();
    await flushPromises();
  }

  it('should highlight the wallet setting after loading rules', async () => {
    await openSettings('#setting-wallet-based-cost-tracking');
    expect(requestHighlight).toHaveBeenCalledWith(SettingsCategoryIds.COST_BASIS, SettingsHighlightIds.WALLET_BASED_COST_TRACKING);
  });

  it('should leave the page in place without a setting link', async () => {
    await openSettings('');
    expect(requestHighlight).not.toHaveBeenCalled();
  });
});
