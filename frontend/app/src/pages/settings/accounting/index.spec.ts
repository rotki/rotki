import { flushPromises, shallowMount, type VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import AnnualCloseSettingsCategory from '@/modules/settings/accounting/AnnualCloseSettingsCategory.vue';
import SettingsPage from '@/modules/settings/controls/SettingsPage.vue';
import { SettingsCategoryIds, SettingsHighlightIds } from '@/modules/settings/setting-highlight-ids';
import * as accountingSettings from '@/modules/settings/settings-registry-accounting';
import AccountingSettingsPage from '@/pages/settings/accounting/index.vue';

const { requestHighlight, route } = await vi.hoisted(async () => {
  const { reactive } = await import('vue');
  return { requestHighlight: vi.fn(), route: reactive({ hash: '' }) };
});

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

  afterEach(() => {
    vi.restoreAllMocks();
  });

  async function openSettings(hash: string): Promise<VueWrapper> {
    route.hash = hash;
    const page = shallowMount(AccountingSettingsPage, {
      global: { stubs: { AccountingRuleSetting: false, SettingsPage: { props: ['navigation'], template: '<div><slot /></div>' } } },
    });
    expect(requestHighlight).not.toHaveBeenCalled();
    await flushPromises();
    return page;
  }

  it('should show and highlight the annual close switch after loading rules', async () => {
    vi.spyOn(accountingSettings, 'isAnnualCloseAvailable').mockReturnValue(true);
    const page = await openSettings('#setting-annual-close');
    expect(page.getComponent(AnnualCloseSettingsCategory).attributes('id')).toBe(SettingsCategoryIds.ANNUAL_CLOSE);
    expect(page.getComponent(SettingsPage).props('navigation')).toContainEqual({
      id: SettingsCategoryIds.ANNUAL_CLOSE,
      label: 'history.annual_close.title',
    });
    expect(requestHighlight).toHaveBeenCalledWith(SettingsCategoryIds.ANNUAL_CLOSE, SettingsHighlightIds.ANNUAL_CLOSE);
  });

  it('should honor an annual link from search while already on the accounting page', async () => {
    vi.spyOn(accountingSettings, 'isAnnualCloseAvailable').mockReturnValue(true);
    await openSettings('');
    route.hash = '#setting-annual-close';
    await nextTick();
    expect(requestHighlight).toHaveBeenCalledWith(SettingsCategoryIds.ANNUAL_CLOSE, SettingsHighlightIds.ANNUAL_CLOSE);
  });

  it('should omit annual close and ignore its anchor when unavailable', async () => {
    vi.spyOn(accountingSettings, 'isAnnualCloseAvailable').mockReturnValue(false);
    const page = await openSettings('#setting-annual-close');
    expect(page.findComponent(AnnualCloseSettingsCategory).exists()).toBe(false);
    expect(page.getComponent(SettingsPage).props('navigation')).not.toContainEqual(expect.objectContaining({ id: SettingsCategoryIds.ANNUAL_CLOSE }));
    expect(requestHighlight).not.toHaveBeenCalled();
  });

  it('should highlight the wallet setting after loading rules', async () => {
    await openSettings('#setting-wallet-based-cost-tracking');
    expect(requestHighlight).toHaveBeenCalledWith(SettingsCategoryIds.COST_BASIS, SettingsHighlightIds.WALLET_BASED_COST_TRACKING);
  });

  it('should leave the page in place without a setting link', async () => {
    await openSettings('');
    expect(requestHighlight).not.toHaveBeenCalled();
  });
});
