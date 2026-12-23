import { shallowMount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import CostBasisSettingsCategory from '@/modules/settings/accounting/CostBasisSettingsCategory.vue';
import SettingSwitch from '@/modules/settings/controls/SettingSwitch.vue';

describe('cost basis settings', () => {
  it('should expose wallet-based tracking', () => {
    const wrapper = shallowMount(CostBasisSettingsCategory, {
      global: { renderStubDefaultSlot: true },
    });
    const settings = wrapper.findAllComponents(SettingSwitch).map(control => control.props('setting'));
    expect(settings).toEqual(['walletBasedCostTracking']);
  });
});
