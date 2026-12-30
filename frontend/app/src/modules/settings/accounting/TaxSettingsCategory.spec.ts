import { shallowMount } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { describe, expect, it } from 'vitest';
import { nextTick } from 'vue';
import HoldingPeriodSetting from '@/modules/settings/accounting/HoldingPeriodSetting.vue';
import TaxFreeSetting from '@/modules/settings/accounting/TaxFreeSetting.vue';
import TaxSettingsCategory from '@/modules/settings/accounting/TaxSettingsCategory.vue';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

describe('tax settings', () => {
  it('should suspend the holding-period exemption for Canada and keep the saved preference', async () => {
    setActivePinia(createPinia());
    const repo = useSettingsRepo();
    repo.updateAccounting({ ...repo.accounting, costBasisMethod: CostBasisMethod.CANADA, taxfreeAfterPeriod: 86400 });
    const wrapper = shallowMount(TaxSettingsCategory, {
      global: { renderStubDefaultSlot: true, stubs: { SettingsItem: false } },
    });

    expect(wrapper.text()).toContain('account_settings.cost_basis_method_settings.canada.inactive');
    expect(wrapper.text()).toContain('account_settings.cost_basis_method_settings.canada.holding_period');
    expect(wrapper.findComponent(TaxFreeSetting).exists()).toBe(false);
    expect(wrapper.findComponent(HoldingPeriodSetting).exists()).toBe(false);
    expect(wrapper.text()).toContain('accounting_settings.trade.holding_period.inactive');

    repo.updateAccounting({ ...repo.accounting, costBasisMethod: CostBasisMethod.FIFO });
    await nextTick();
    expect(wrapper.text()).toContain('accounting_settings.trade.descriptions.tax_free');
    expect(wrapper.findComponent(TaxFreeSetting).exists()).toBe(true);
    expect(repo.accounting.taxfreeAfterPeriod).toBe(86400);
    expect(wrapper.findComponent(HoldingPeriodSetting).exists()).toBe(true);

    repo.updateAccounting({ ...repo.accounting, holdingPeriodEnabled: true, taxfreeAfterPeriod: null });
    await nextTick();
    expect(wrapper.findComponent(TaxFreeSetting).exists()).toBe(false);
    expect(wrapper.text()).toContain('accounting_settings.trade.holding_period.disable_split');
  });

  it('should leave the holding period untouched and explain why it is inactive under UK rules', async () => {
    setActivePinia(createPinia());
    const repo = useSettingsRepo();
    repo.updateAccounting({ ...repo.accounting, costBasisMethod: CostBasisMethod.UK, taxfreeAfterPeriod: 86400 });
    const wrapper = shallowMount(TaxSettingsCategory, {
      global: {
        renderStubDefaultSlot: true,
        stubs: { SettingsItem: { template: '<div><slot name="subtitle" /><slot /></div>' } },
      },
    });
    expect(wrapper.text()).toContain('accounting_settings.trade.descriptions.uk_holding_period');
    expect(wrapper.text()).not.toContain('accounting_settings.trade.descriptions.tax_free');
    expect(wrapper.findComponent(TaxFreeSetting).exists()).toBe(false);
    expect(wrapper.findComponent(HoldingPeriodSetting).exists()).toBe(false);
    expect(wrapper.text()).toContain('accounting_settings.trade.holding_period.inactive');

    repo.updateAccounting({ ...repo.accounting, costBasisMethod: CostBasisMethod.ACB });
    await nextTick();
    expect(wrapper.text()).toContain('accounting_settings.trade.descriptions.tax_free');
    expect(wrapper.findComponent(TaxFreeSetting).exists()).toBe(true);
    expect(repo.accounting.taxfreeAfterPeriod).toBe(86400);
    expect(wrapper.findComponent(HoldingPeriodSetting).exists()).toBe(true);

    repo.updateAccounting({ ...repo.accounting, holdingPeriodEnabled: true, taxfreeAfterPeriod: null });
    await nextTick();
    expect(wrapper.findComponent(TaxFreeSetting).exists()).toBe(false);
    expect(wrapper.text()).toContain('accounting_settings.trade.holding_period.disable_split');
  });
});
