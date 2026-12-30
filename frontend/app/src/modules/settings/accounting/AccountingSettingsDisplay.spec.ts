import { BigNumber } from '@rotki/common';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import AccountingSettingsDisplay, { type DisplayableAccountingSettings } from '@/modules/settings/accounting/AccountingSettingsDisplay.vue';
import { CostBasisMethod, LiquidityPoolProfitCalculationMethod } from '@/modules/settings/types/user-settings';

function makeDisplaySettings(overrides: Partial<DisplayableAccountingSettings> = {}): DisplayableAccountingSettings {
  return {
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
  });
}

describe('accountingSettingsDisplay', () => {
  it('should use the country name and describe the French portfolio method', () => {
    const wrapper = mountDisplay({ accountingSettings: makeDisplaySettings({ costBasisMethod: CostBasisMethod.FRANCE }) });
    expect(wrapper.text()).toContain('account_settings.cost_basis_method_settings.france (account_settings.cost_basis_method_settings.labels.france)');
  });

  it('should render report settings with taxfree days and boolean No when disabled', () => {
    const wrapper = mountDisplay({
      accountingSettings: makeDisplaySettings({
        taxfreeAfterPeriod: 86400 * 1.5,
      }),
      testIdPrefix: 'setting',
    });

    expect(wrapper.get('[data-testid="setting-profit_currency"]').text()).toContain('EUR');
    expect(wrapper.text()).toContain('FIFO (account_settings.cost_basis_method_settings.labels.fifo)');
    expect(wrapper.get('[data-testid="setting-taxfree_after_period"]').text()).toContain('account_settings_display.days::2');
    expect(wrapper.text()).not.toContain('account_settings_display.treat_eth2_as_eth');
    expect(wrapper.find('[data-testid="setting-negative_balance_dust_threshold"]').exists()).toBe(false);

    const roundedDown = mountDisplay({
      accountingSettings: makeDisplaySettings({
        taxfreeAfterPeriod: 86400 * 365.4,
      }),
      testIdPrefix: 'setting',
    });
    expect(roundedDown.get('[data-testid="setting-taxfree_after_period"]').text()).toContain('account_settings_display.days::365');

    const disabled = mountDisplay({
      accountingSettings: makeDisplaySettings({
        taxfreeAfterPeriod: null,
      }),
      testIdPrefix: 'setting',
    });
    expect(disabled.get('[data-testid="setting-taxfree_after_period"]').text()).toContain('account_settings_display.no');
  });

  it.each([true, false])('should show wallet-based cost tracking as %s from the report', (enabled) => {
    const wrapper = mountDisplay({
      accountingSettings: makeDisplaySettings({ walletBasedCostTracking: enabled }),
      testIdPrefix: 'pnl-setting',
    });
    expect(wrapper.get('[data-testid="pnl-setting-wallet_based_cost_tracking"]').text()).toContain(
      enabled ? 'account_settings_display.yes' : 'account_settings_display.no',
    );
  });

  it('should show the country label for a UK report', () => {
    const wrapper = mountDisplay({
      accountingSettings: makeDisplaySettings({ costBasisMethod: CostBasisMethod.UK }),
      testIdPrefix: 'pnl-setting',
    });
    const method = wrapper.get('[data-testid="pnl-setting-cost_basis_method"]').text();
    expect(method).toContain('account_settings.cost_basis_method_settings.labels.uk');
    expect(method).not.toContain('UK (');
  });

  it('should support optional fields and a zero taxfree period', () => {
    const wrapper = mountDisplay({
      accountingSettings: makeDisplaySettings({
        taxfreeAfterPeriod: 0,
        treatEth2AsEth: true,
      }),
      testIdPrefix: 'pnl-setting',
    });

    expect(wrapper.get('[data-testid="pnl-setting-profit_currency"]').text()).toContain('EUR');
    expect(wrapper.get('[data-testid="pnl-setting-taxfree_after_period"]').text()).toContain('account_settings_display.no');
    expect(wrapper.get('[data-testid="pnl-setting-treat_eth2_as_eth"]').text()).toContain('account_settings_display.yes');
  });

  it.each(Object.values(LiquidityPoolProfitCalculationMethod))('should name the %s liquidity pool profit method', (method) => {
    const wrapper = mountDisplay({
      accountingSettings: makeDisplaySettings({ lpProfitCalculationMethod: method }),
      testIdPrefix: 'pnl-setting',
    });
    expect(wrapper.get('[data-testid="pnl-setting-lp_profit_calculation_method"]').text()).toContain(`account_settings.lp_profit_method_settings.labels.${method}`);
  });

  it('should leave the liquidity pool profit method out when the report has none', () => {
    const wrapper = mountDisplay({ testIdPrefix: 'pnl-setting' });
    expect(wrapper.find('[data-testid="pnl-setting-lp_profit_calculation_method"]').exists()).toBe(false);
  });

  it('should render negativeBalanceDustThreshold for BigNumber, string, scientific notation, and disabled zero values', () => {
    const decimalWrapper = mountDisplay({
      accountingSettings: makeDisplaySettings({
        negativeBalanceDustThreshold: new BigNumber('0.0001'),
      }),
      testIdPrefix: 'pnl-setting',
    });
    expect(decimalWrapper.get('[data-testid="pnl-setting-negative_balance_dust_threshold"]').text()).toContain('0.0001');

    const tinyWrapper = mountDisplay({
      accountingSettings: makeDisplaySettings({
        negativeBalanceDustThreshold: '0.000000000000000001',
      }),
      testIdPrefix: 'pnl-setting',
    });
    expect(tinyWrapper.get('[data-testid="pnl-setting-negative_balance_dust_threshold"]').text()).toContain('1e-18');

    const zeroWrapper = mountDisplay({
      accountingSettings: makeDisplaySettings({
        negativeBalanceDustThreshold: new BigNumber('0'),
      }),
      testIdPrefix: 'pnl-setting',
    });
    expect(zeroWrapper.get('[data-testid="pnl-setting-negative_balance_dust_threshold"]').text()).toContain('account_settings_display.disabled');
  });

  it('should use 3 desktop columns for 9 items to avoid an orphan row and keep 4 columns for 8 items', () => {
    const eightItems = mountDisplay({ accountingSettings: makeDisplaySettings({ treatEth2AsEth: false }) });
    expect(eightItems.findAll('dl > div')).toHaveLength(8);
    expect(eightItems.get('dl').classes()).toContain('@3xl:grid-cols-4');

    const nineItems = mountDisplay({
      accountingSettings: makeDisplaySettings({
        negativeBalanceDustThreshold: new BigNumber('0.0001'),
        treatEth2AsEth: false,
      }),
    });
    expect(nineItems.findAll('dl > div')).toHaveLength(9);
    expect(nineItems.get('dl').classes()).toContain('@3xl:grid-cols-3');
  });

  it('should show every setting under its subtitle by default', () => {
    const wrapper = mountDisplay({ testIdPrefix: 'setting' });

    expect(wrapper.get('p').text()).toBe('account_settings_display.subtitle');
    expect(wrapper.find('[data-testid="accounting-settings-toggle"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="setting-include_gas_costs"]').exists()).toBe(true);
  });

  it('should use the country name in the Canadian report summary and details', async () => {
    const wrapper = mountDisplay({
      accountingSettings: makeDisplaySettings({ costBasisMethod: CostBasisMethod.CANADA }),
      collapsible: true,
      testIdPrefix: 'setting',
    });
    expect(wrapper.get('[data-testid="accounting-settings-summary"]').text()).toContain('account_settings.cost_basis_method_settings.canada.name');
    await wrapper.get('[data-testid="accounting-settings-toggle"]').trigger('click');
    expect(wrapper.get('[data-testid="setting-cost_basis_method"]').text()).toContain('account_settings.cost_basis_method_settings.canada.name (account_settings.cost_basis_method_settings.labels.canada)');
  });

  it('should start as a summary and open on click when collapsible', async () => {
    const wrapper = mountDisplay({ collapsible: true, testIdPrefix: 'setting' });
    const toggle = wrapper.get('[data-testid="accounting-settings-toggle"]');

    expect(toggle.attributes('aria-expanded')).toBe('false');
    expect(wrapper.get('[data-testid="accounting-settings-summary"]').text()).toContain('EUR');
    expect(wrapper.find('[data-testid="setting-include_gas_costs"]').exists()).toBe(false);

    await toggle.trigger('click');
    expect(toggle.attributes('aria-expanded')).toBe('true');
    expect(wrapper.find('[data-testid="setting-include_gas_costs"]').exists()).toBe(true);
  });
});
