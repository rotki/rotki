import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import AccountingSettingsDisplay, { type DisplayableAccountingSettings } from '@/modules/reports/AccountingSettingsDisplay.vue';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

function makeDisplaySettings(overrides: Partial<DisplayableAccountingSettings> = {}): DisplayableAccountingSettings {
  return {
    calculatePastCostBasis: true,
    costBasisMethod: CostBasisMethod.FIFO,
    ethStakingTaxableAfterWithdrawalEnabled: true,
    includeCrypto2crypto: true,
    includeFeesInCostBasis: false,
    includeGasCosts: true,
    profitCurrency: 'EUR',
    taxfreeAfterPeriod: 365 * 86400,
    ...overrides,
  };
}

function mountDisplay(
  props: Partial<InstanceType<typeof AccountingSettingsDisplay>['$props']> = {},
  slots: Record<string, string> = {},
): VueWrapper {
  return mount(AccountingSettingsDisplay, {
    global: {
      stubs: {
        RuiIcon: RuiIconStub,
      },
    },
    props: {
      accountingSettings: makeDisplaySettings(),
      ...props,
    },
    slots,
  });
}

describe('accountingSettingsDisplay', () => {
  it('should render report settings with unrounded taxfree days and boolean No when disabled by default', () => {
    const wrapper = mountDisplay({
      accountingSettings: makeDisplaySettings({
        taxfreeAfterPeriod: 86400 * 1.5,
      }),
    });

    expect(wrapper.text()).toContain('EUR');
    expect(wrapper.text()).toContain('FIFO (account_settings.cost_basis_method_settings.labels.fifo)');
    expect(wrapper.text()).toContain('account_settings_display.days::1.5');
    expect(wrapper.text()).toContain('account_settings_display.past_cost_basis');
    expect(wrapper.text()).not.toContain('account_settings_display.treat_eth2_as_eth');

    const disabled = mountDisplay({
      accountingSettings: makeDisplaySettings({
        taxfreeAfterPeriod: null,
      }),
      testIdPrefix: 'setting',
    });
    expect(disabled.get('[data-testid="setting-taxfree_after_period"]').text()).toContain('account_settings_display.no');
  });

  it('should support rounded taxfree days, custom disabled label, treatEth2AsEth, and header-action slot', () => {
    const wrapper = mountDisplay(
      {
        accountingSettings: makeDisplaySettings({
          calculatePastCostBasis: undefined,
          taxfreeAfterPeriod: 365 * 86400 + 3600,
          treatEth2AsEth: true,
        }),
        roundTaxfreeDays: true,
        taxfreeDisabledLabel: 'Disabled',
        testIdPrefix: 'pnl-setting',
      },
      {
        'header-action': '<a data-testid="header-action-link">Edit</a>',
      },
    );

    expect(wrapper.get('[data-testid="pnl-setting-taxfree_after_period"]').text()).toContain('account_settings_display.days::365');
    expect(wrapper.find('[data-testid="pnl-setting-calculate_past_cost_basis"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-setting-treat_eth2_as_eth"]').text()).toContain('account_settings_display.yes');
    expect(wrapper.get('[data-testid="header-action-link"]').text()).toBe('Edit');

    const zeroPeriod = mountDisplay({
      accountingSettings: makeDisplaySettings({
        taxfreeAfterPeriod: 0,
      }),
      taxfreeDisabledLabel: 'Disabled',
      testIdPrefix: 'pnl-setting',
    });
    expect(zeroPeriod.get('[data-testid="pnl-setting-taxfree_after_period"]').text()).toContain('Disabled');
  });

  it('should fall back to uppercased method identifier when not in costBasisMethodData', () => {
    const wrapper = mountDisplay({
      accountingSettings: makeDisplaySettings({
        // eslint-disable-next-line @typescript-eslint/consistent-type-assertions -- test unknown method fallback
        costBasisMethod: 'custom_method' as CostBasisMethod,
      }),
      testIdPrefix: 'setting',
    });

    expect(wrapper.get('[data-testid="setting-cost_basis_method"]').text()).toContain('CUSTOM_METHOD');
  });
});
