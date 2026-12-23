import { BigNumber, bigNumberify } from '@rotki/common';
import { updateGeneralSettings } from '@test/utils/general-settings';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, type Pinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import ReconciliationAmount from '@/modules/history/reconciliation/components/ReconciliationAmount.vue';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import CopyTooltip from '@/modules/shell/components/CopyTooltip.vue';

let pinia: Pinia;

function mountAmount(props: { amount: BigNumber | null; signed?: boolean }): VueWrapper {
  return mount(ReconciliationAmount, {
    global: { plugins: [pinia] },
    props,
  });
}

describe('reconciliation amount', () => {
  beforeEach(() => {
    pinia = createPinia();
    setActivePinia(pinia);
    updateGeneralSettings({ uiFloatingPrecision: 2 });
    useSettingsRepo().updateFrontend({ amountRoundingMode: BigNumber.ROUND_UP, subscriptDecimals: false });
  });

  it('should show an unavailable mark for a null amount instead of a zero', () => {
    const wrapper = mountAmount({ amount: null });

    expect(wrapper.find('[data-testid="reconciliation-amount-unavailable"]').exists()).toBe(true);
  });

  it('should sign a positive difference explicitly', () => {
    const wrapper = mountAmount({ amount: bigNumberify('195.9'), signed: true });

    expect(wrapper.get('[data-testid="display-amount"]').text()).toBe('+195.90');
  });

  it('should leave a negative value with its own sign', () => {
    const wrapper = mountAmount({ amount: bigNumberify('-1.88'), signed: true });

    expect(wrapper.text()).not.toContain('+');
    expect(wrapper.text()).toContain('-1.88');
  });

  it.each([
    ['1.2345', '<+1.24'],
    ['-1.2345', '>-1.24'],
    ['-0.00123', '>-0.01'],
    ['0.00123', '<+0.01'],
    ['-0.001234567891234567', '>-0.01'],
    ['0.001234567891234567', '<+0.01'],
  ])('should place the sign after the comparison for %s and keep the exact change available', (value, expected) => {
    const wrapper = mountAmount({ amount: bigNumberify(value), signed: true });

    expect(wrapper.text()).toBe(expected);
    expect(wrapper.getComponent(CopyTooltip).props()).toMatchObject({ tooltip: value, value });
  });

  it('should choose the comparison after scrambling the change', () => {
    useSettingsRepo().updateFrontend({ scrambleData: true, scrambleMultiplier: 1.02 });
    const wrapper = mountAmount({ amount: bigNumberify('0.01'), signed: true });

    expect(wrapper.text()).toBe('<+0.02');
    expect(wrapper.getComponent(CopyTooltip).props('value')).toBe('0.0102');
  });
});
