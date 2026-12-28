import { shallowMount } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { describe, expect, it } from 'vitest';
import { nextTick } from 'vue';
import HoldingPeriodSetting from '@/modules/settings/accounting/HoldingPeriodSetting.vue';
import TaxFreeSetting from '@/modules/settings/accounting/TaxFreeSetting.vue';
import TaxSettingsCategory from '@/modules/settings/accounting/TaxSettingsCategory.vue';
import SettingNumber from '@/modules/settings/controls/SettingNumber.vue';
import SettingSelect from '@/modules/settings/controls/SettingSelect.vue';
import SettingSwitch from '@/modules/settings/controls/SettingSwitch.vue';
import { defaultAccountingSettings } from '@/modules/settings/factories';
import { useSettingsRepo } from '@/modules/settings/settings-repo';

describe('holding period settings', () => {
  it('should prevent conflicting treatments and only show the threshold when enabled', async () => {
    setActivePinia(createPinia());
    const repo = useSettingsRepo();
    const settings = defaultAccountingSettings();
    repo.updateAccounting({ ...settings, taxfreeAfterPeriod: 86400 });
    const wrapper = shallowMount(TaxSettingsCategory, {
      global: { renderStubDefaultSlot: true, stubs: { HoldingPeriodSetting: false } },
    });
    const period = wrapper.getComponent(HoldingPeriodSetting);
    expect(period.getComponent(SettingSwitch).attributes('disabled')).toBe('true');
    expect(period.text()).toContain('accounting_settings.trade.holding_period.disable_exemption');
    expect(period.findComponent(SettingNumber).exists()).toBe(false);
    expect(wrapper.findComponent(TaxFreeSetting).exists()).toBe(true);
    repo.updateAccounting(settings);
    await nextTick();
    expect(period.getComponent(SettingSwitch).attributes('disabled')).toBe('false');
    repo.updateAccounting({ ...settings, holdingPeriodEnabled: true });
    await nextTick();
    expect(wrapper.findComponent(TaxFreeSetting).exists()).toBe(false);
    expect(wrapper.text()).toContain('accounting_settings.trade.holding_period.disable_split');
    const field = period.getComponent(SettingNumber);
    expect(field.props('setting')).toBe('holdingPeriodLength');
    expect(field.props('schema')?.safeParse({ value: '1.5' }).success).toBe(false);
    expect(field.props('schema')?.safeParse({ value: '12' }).success).toBe(true);
    expect(period.getComponent(SettingSelect).props()).toMatchObject({ setting: 'holdingPeriodUnit' });
  });
});
