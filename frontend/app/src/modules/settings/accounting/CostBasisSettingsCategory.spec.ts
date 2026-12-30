import { shallowMount } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, ref, type Ref } from 'vue';
import CostBasisSettingsCategory from '@/modules/settings/accounting/CostBasisSettingsCategory.vue';
import HoldingPeriodSetting from '@/modules/settings/accounting/HoldingPeriodSetting.vue';
import TaxSettingsCategory from '@/modules/settings/accounting/TaxSettingsCategory.vue';
import SettingSwitch from '@/modules/settings/controls/SettingSwitch.vue';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

const method = ref<CostBasisMethod>(CostBasisMethod.FIFO);
vi.mock('@/modules/settings/use-setting', () => ({
  useSetting: (key: string): Ref<CostBasisMethod> | Ref<boolean> => key === 'costBasisMethod' ? method : ref<boolean>(false),
}));

describe('cost basis settings', () => {
  beforeEach(() => {
    set(method, CostBasisMethod.FIFO);
  });

  it('should explain fixed French accounting rules and restore the usual controls for other methods', async () => {
    set(method, CostBasisMethod.FRANCE);
    const global = { renderStubDefaultSlot: true };
    const basis = shallowMount(CostBasisSettingsCategory, { global });
    const tax = shallowMount(TaxSettingsCategory, { global });
    expect(basis.text()).toContain('account_settings.cost_basis_method_settings.fixed.wallet');
    expect(basis.text()).toContain('account_settings.cost_basis_method_settings.fixed.fees');
    expect(tax.text()).toContain('account_settings.cost_basis_method_settings.fixed.swaps');
    expect(tax.text()).toContain('account_settings.cost_basis_method_settings.fixed.holding_period');
    expect(basis.findComponent(SettingSwitch).exists()).toBe(false);
    expect(tax.findComponent({ name: 'TaxFreeSetting' }).exists()).toBe(false);
    expect(tax.findComponent(HoldingPeriodSetting).exists()).toBe(false);
    expect(tax.text()).toContain('accounting_settings.trade.holding_period.inactive');
    set(method, CostBasisMethod.FIFO);
    await nextTick();
    expect(basis.getComponent(SettingSwitch).props('setting')).toBe('walletBasedCostTracking');
    expect(tax.findComponent({ name: 'TaxFreeSetting' }).exists()).toBe(true);
    expect(tax.findComponent(HoldingPeriodSetting).exists()).toBe(true);
  });

  it('should expose wallet-based tracking', () => {
    const wrapper = shallowMount(CostBasisSettingsCategory, { global: { renderStubDefaultSlot: true } });
    const settings = wrapper.findAllComponents(SettingSwitch).map(control => control.props('setting'));
    expect(settings).toEqual(['walletBasedCostTracking']);
  });

  it('should explain Canada and suspend separate wallet tracking only while selected', async () => {
    set(method, CostBasisMethod.CANADA);
    const wrapper = shallowMount(CostBasisSettingsCategory, {
      global: { renderStubDefaultSlot: true, stubs: { SettingsItem: false } },
    });
    expect(wrapper.text()).toContain('account_settings.cost_basis_method_settings.canada.description');
    expect(wrapper.text()).toContain('account_settings.cost_basis_method_settings.canada.scope');
    expect(wrapper.text()).toContain('account_settings.cost_basis_method_settings.canada.wallets');
    expect(wrapper.text()).toContain('account_settings.cost_basis_method_settings.canada.inactive');
    expect(wrapper.findComponent(SettingSwitch).exists()).toBe(false);

    set(method, CostBasisMethod.ACB);
    await nextTick();
    expect(wrapper.text()).not.toContain('account_settings.cost_basis_method_settings.canada.');
    expect(wrapper.text()).toContain('accounting_settings.trade.descriptions.cost_basis_method');
    expect(wrapper.text()).toContain('accounting_settings.trade.descriptions.wallet_based_cost_tracking');
    expect(wrapper.getComponent(SettingSwitch).props('setting')).toBe('walletBasedCostTracking');
  });

  it('should explain UK matching and show the effective pooling rule until the user switches back', async () => {
    set(method, CostBasisMethod.UK);
    const wrapper = shallowMount(CostBasisSettingsCategory, {
      global: { renderStubDefaultSlot: true, stubs: { SettingsItem: false } },
    });
    expect(wrapper.text()).toContain('accounting_settings.trade.descriptions.uk_matching');
    expect(wrapper.text()).toContain('accounting_settings.trade.descriptions.uk_guidance');
    expect(wrapper.text()).toContain('accounting_settings.trade.descriptions.uk_fees');
    expect(wrapper.text()).toContain('accounting_settings.trade.descriptions.uk_wallets');
    expect(wrapper.text()).not.toContain('accounting_settings.trade.descriptions.wallet_based_cost_tracking');
    expect(wrapper.findComponent(SettingSwitch).exists()).toBe(false);

    set(method, CostBasisMethod.FIFO);
    await nextTick();
    expect(wrapper.text()).toContain('accounting_settings.trade.descriptions.cost_basis_method');
    expect(wrapper.text()).toContain('accounting_settings.trade.descriptions.wallet_based_cost_tracking');
    expect(wrapper.getComponent(SettingSwitch).props('setting')).toBe('walletBasedCostTracking');
  });
});
