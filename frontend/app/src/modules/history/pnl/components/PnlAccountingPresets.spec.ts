import type { useAccountingSettings } from '@/modules/settings/accounting/use-accounting-settings';
import type { useSettingsOperations } from '@/modules/settings/use-settings-operations';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import PnlAccountingPresets from '@/modules/history/pnl/components/PnlAccountingPresets.vue';
import { createRuiPlugin } from '@/plugins/rui';

const { resetToDefaults, update } = vi.hoisted(() => ({
  resetToDefaults: vi.fn<ReturnType<typeof useAccountingSettings>['resetToDefaults']>(),
  update: vi.fn<ReturnType<typeof useSettingsOperations>['update']>(),
}));

vi.mock('@/modules/settings/accounting/use-accounting-settings', () => ({
  useAccountingSettings: (): { resetToDefaults: typeof resetToDefaults } => ({ resetToDefaults }),
}));

vi.mock('@/modules/settings/use-settings-operations', () => ({
  useSettingsOperations: (): { update: typeof update } => ({ update }),
}));

const apply = '[data-testid=pnl-preset-apply]';
const reset = '[data-testid=pnl-preset-reset] input[type=checkbox]';
const open = '[data-testid=pnl-presets-button]';

async function openPresets(): Promise<VueWrapper> {
  const wrapper = mount(PnlAccountingPresets, {
    global: {
      plugins: [createRuiPlugin({})],
      stubs: {
        RuiIcon: RuiIconStub,
        RuiMenu: {
          emits: ['update:modelValue'],
          props: ['modelValue'],
          template: '<div><slot name="activator" :attrs="{ onClick: () => $emit(\'update:modelValue\', true) }" /><slot v-if="modelValue" /></div>',
        },
      },
    },
    props: { processing: false },
  });
  await wrapper.get(open).trigger('click');
  return wrapper;
}

describe('pnl accounting presets', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    update.mockReset().mockResolvedValue({ success: true });
    resetToDefaults.mockReset().mockResolvedValue({ success: true });
  });

  it.each([
    ['ca', 'CAD', 'canada', { costBasisMethod: 'canada', includeCrypto2crypto: true, includeFeesInCostBasis: true }],
    ['fr', 'EUR', 'france', { costBasisMethod: 'france' }],
    ['de', 'EUR', 'germany', {
      costBasisMethod: 'fifo',
      holdingPeriodEnabled: false,
      includeCrypto2crypto: true,
      includeFeesInCostBasis: true,
      taxfreeAfterPeriod: 31536000,
      walletBasedCostTracking: true,
    }],
    ['gb', 'GBP', 'uk', { costBasisMethod: 'uk', includeCrypto2crypto: true, includeFeesInCostBasis: true }],
    ['us', 'USD', 'us', {
      costBasisMethod: 'fifo',
      holdingPeriodEnabled: true,
      holdingPeriodLength: 1,
      holdingPeriodUnit: 'years',
      includeCrypto2crypto: true,
      includeFeesInCostBasis: true,
      taxfreeAfterPeriod: -1,
      walletBasedCostTracking: true,
    }],
  ] as const)('should preview %s and write only the preset fields in a single request by default', async (country, currency, description, settings) => {
    const wrapper = await openPresets();
    expect(wrapper.get('[data-testid=pnl-preset-disclaimer]').text()).toBe('history.pnl.presets.disclaimer');
    expect(wrapper.get(apply).attributes('disabled')).toBeDefined();
    await wrapper.get(`[data-testid=pnl-preset-${country}]`).trigger('click');
    const preview = wrapper.get('[data-testid=pnl-preset-preview]').text();
    expect(preview).toContain(currency === 'USD'
      ? 'history.pnl.presets.currency_unchanged::USD'
      : `history.pnl.presets.currency::USD, ${currency}`);
    expect(preview).toContain(`history.pnl.presets.${description}`);
    expect(update).not.toHaveBeenCalled();
    await wrapper.get(apply).trigger('click');
    await flushPromises();

    expect(update).toHaveBeenCalledExactlyOnceWith({ ...settings, mainCurrency: currency });
    expect(resetToDefaults).not.toHaveBeenCalled();
    expect(wrapper.emitted('applied')).toHaveLength(1);
    expect(wrapper.find(apply).exists()).toBe(false);
  });

  it('should warn before resetting and restore the other accounting defaults only on explicit request', async () => {
    const wrapper = await openPresets();
    await wrapper.get('[data-testid=pnl-preset-gb]').trigger('click');
    await wrapper.get(reset).setValue(true);
    expect(wrapper.text()).toContain('history.pnl.presets.warning');
    expect(wrapper.get(apply).text()).toBe('history.pnl.presets.reset_apply');
    expect(resetToDefaults).not.toHaveBeenCalled();
    await wrapper.get(apply).trigger('click');
    await flushPromises();

    expect(update).toHaveBeenCalledExactlyOnceWith({
      costBasisMethod: 'uk',
      ethStakingTaxableAfterWithdrawalEnabled: true,
      holdingPeriodEnabled: false,
      holdingPeriodLength: 1,
      holdingPeriodUnit: 'years',
      includeCrypto2crypto: true,
      includeFeesInCostBasis: true,
      includeGasCosts: true,
      lpProfitCalculationMethod: 'value',
      mainCurrency: 'GBP',
      negativeBalanceDustThreshold: '0.000000000000000001',
      taxfreeAfterPeriod: 31536000,
      walletBasedCostTracking: false,
    });
    expect(resetToDefaults).toHaveBeenCalledOnce();
    expect(wrapper.emitted('applied')).toHaveLength(1);
  });

  it('should forget the destructive choice on changing country or cancelling and block saves during processing', async () => {
    const wrapper = await openPresets();
    await wrapper.get('[data-testid=pnl-preset-us]').trigger('click');
    await wrapper.get(reset).setValue(true);
    await wrapper.get('[data-testid=pnl-preset-ca]').trigger('click');
    expect(wrapper.get(apply).text()).toBe('history.pnl.presets.apply');
    await wrapper.get(reset).setValue(true);
    await wrapper.get('[data-testid=pnl-preset-cancel]').trigger('click');
    await wrapper.get(open).trigger('click');
    expect(wrapper.get(apply).attributes('disabled')).toBeDefined();
    expect(wrapper.text()).not.toContain('history.pnl.presets.warning');
    await wrapper.get('[data-testid=pnl-preset-ca]').trigger('click');
    await wrapper.setProps({ processing: true });
    expect(wrapper.get(apply).attributes('disabled')).toBeDefined();
    expect(update).not.toHaveBeenCalled();
    expect(resetToDefaults).not.toHaveBeenCalled();
  });

  it('should keep the selection and leave rules untouched when the settings write fails', async () => {
    update.mockResolvedValueOnce({ message: 'Currency rejected', success: false });
    const wrapper = await openPresets();
    await wrapper.get('[data-testid=pnl-preset-fr]').trigger('click');
    await wrapper.get(reset).setValue(true);
    await wrapper.get(apply).trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid=failure-strip]').text()).toContain('history.pnl.presets.save_failed: Currency rejected');
    expect(wrapper.get(apply).attributes('disabled')).toBeUndefined();
    expect(resetToDefaults).not.toHaveBeenCalled();
    expect(wrapper.emitted('applied')).toBeUndefined();
  });

  it('should block repeat submissions until the reset finishes and refresh saved settings even if the reset fails', async () => {
    let finishReset!: () => void;
    resetToDefaults.mockReturnValueOnce(new Promise((resolve) => {
      finishReset = (): void => resolve({ message: 'Defaults unavailable', success: false });
    }));
    const wrapper = await openPresets();
    await wrapper.get('[data-testid=pnl-preset-ca]').trigger('click');
    await wrapper.get(reset).setValue(true);
    await wrapper.get(apply).trigger('click');
    await flushPromises();
    expect(wrapper.get(apply).attributes('disabled')).toBeDefined();
    expect(wrapper.get(reset).attributes('disabled')).toBeDefined();
    expect(wrapper.emitted('applied')).toBeUndefined();
    finishReset();
    await flushPromises();
    expect(wrapper.get('[data-testid=failure-strip]').text()).toContain('history.pnl.presets.reset_failed: Defaults unavailable');
    expect(wrapper.emitted('applied')).toHaveLength(1);
    expect(wrapper.get(apply).attributes('disabled')).toBeUndefined();
  });
});
