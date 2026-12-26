import { shallowMount } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import CostBasisSettingsCategory from '@/modules/settings/accounting/CostBasisSettingsCategory.vue';
import SettingSwitch from '@/modules/settings/controls/SettingSwitch.vue';

describe('cost basis settings', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it.each([true, false])('should expose wallet-based tracking only when history accounting is enabled (%s)', (enabled) => {
    vi.stubEnv('VITE_ACCOUNTING_UPDATE', enabled ? 'true' : '');
    const wrapper = shallowMount(CostBasisSettingsCategory, {
      global: { renderStubDefaultSlot: true },
    });
    const settings = wrapper.findAllComponents(SettingSwitch).map(control => control.props('setting'));
    expect(settings).toEqual(enabled ? ['walletBasedCostTracking'] : []);
  });
});
