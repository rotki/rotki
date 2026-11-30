import { BigNumber } from '@rotki/common';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import { defineComponent } from 'vue';
import PnlRulesAndSettingsSection from '@/modules/history/pnl/components/PnlRulesAndSettingsSection.vue';
import { type PnlAppliedRule, type PnlCostBasisSettings, PnlRuleScope } from '@/modules/history/pnl/types';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';
import { createRuiPlugin } from '@/plugins/rui';

const FiatDisplayStub = defineComponent({
  name: 'FiatDisplay',
  props: {
    currency: { default: undefined, type: String },
    pnl: { default: false, type: Boolean },
    value: { default: undefined, type: Object },
  },
  template: '<span data-testid="fiat-display" :data-currency="currency" :data-pnl="String(pnl)">{{ value?.toFixed?.() ?? "" }}</span>',
});

const AccountingRuleEventCellStub = defineComponent({
  name: 'AccountingRuleEventCell',
  props: {
    eventSubtype: { required: true, type: String },
    eventType: { required: true, type: String },
  },
  template: '<span data-testid="rule-event-cell">{{ eventType }}/{{ eventSubtype }}</span>',
});

const CounterpartyDisplayStub = defineComponent({
  name: 'CounterpartyDisplay',
  props: {
    counterparty: { required: true, type: String },
    size: { default: undefined, type: String },
  },
  template: '<span data-testid="counterparty-display">{{ counterparty }}</span>',
});

const RouterLinkStub = defineComponent({
  name: 'RouterLink',
  props: {
    to: { required: true, type: [String, Object] },
  },
  template: '<a data-testid="router-link"><slot /></a>',
});

function makeSettings(overrides: Partial<PnlCostBasisSettings> = {}): PnlCostBasisSettings {
  return {
    costBasisMethod: CostBasisMethod.FIFO,
    ethStakingTaxableAfterWithdrawalEnabled: true,
    includeCrypto2crypto: true,
    includeFeesInCostBasis: false,
    includeGasCosts: true,
    mainCurrency: 'EUR',
    taxfreeAfterPeriod: 365 * 86400,
    treatEth2AsEth: false,
    ...overrides,
  };
}

function makeRule(overrides: Partial<PnlAppliedRule> & { identifier: number }): PnlAppliedRule {
  return {
    accountingTreatment: null,
    countCostBasisPnl: true,
    countEntireAmountSpend: false,
    counterparty: null,
    eventIds: null,
    eventSubtype: 'spend',
    eventType: 'trade',
    matchedEvents: 3,
    pnlImpact: new BigNumber('250.5'),
    scope: PnlRuleScope.DEFAULT,
    taxable: true,
    ...overrides,
  };
}

function makeSampleRules(): PnlAppliedRule[] {
  return [
    makeRule({
      accountingTreatment: 'swap',
      identifier: 1,
      matchedEvents: 5,
      pnlImpact: new BigNumber('1200'),
      scope: PnlRuleScope.DEFAULT,
      taxable: true,
    }),
    makeRule({
      accountingTreatment: null,
      countCostBasisPnl: false,
      countEntireAmountSpend: true,
      counterparty: 'uniswap_v3',
      eventSubtype: 'fee',
      eventType: 'spend',
      identifier: 2,
      matchedEvents: 4,
      pnlImpact: new BigNumber('-42.25'),
      scope: PnlRuleScope.PROTOCOL,
      taxable: true,
    }),
    makeRule({
      accountingTreatment: 'basis transfer',
      countCostBasisPnl: false,
      countEntireAmountSpend: false,
      eventIds: [4821],
      eventSubtype: 'none',
      eventType: 'transfer',
      identifier: 3,
      matchedEvents: 1,
      pnlImpact: new BigNumber('0'),
      scope: PnlRuleScope.EVENT_OVERRIDE,
      taxable: false,
    }),
  ];
}

function mountSection(props: Partial<InstanceType<typeof PnlRulesAndSettingsSection>['$props']> = {}): VueWrapper {
  return mount(PnlRulesAndSettingsSection, {
    global: {
      plugins: [createRuiPlugin({})],
      stubs: {
        AccountingRuleEventCell: AccountingRuleEventCellStub,
        CounterpartyDisplay: CounterpartyDisplayStub,
        FiatDisplay: FiatDisplayStub,
        RouterLink: RouterLinkStub,
        RuiIcon: RuiIconStub,
      },
    },
    props: {
      appliedRules: makeSampleRules(),
      profitCurrency: 'EUR',
      settings: makeSettings(),
      unruledEventsCount: 0,
      ...props,
    },
  });
}

describe('pnlRulesAndSettingsSection', () => {
  it('should render all 8 COST_BASIS_SETTINGS and the accounting settings link', () => {
    const wrapper = mountSection();

    expect(wrapper.get('[data-testid="pnl-setting-main_currency"]').text()).toContain('EUR');
    expect(wrapper.get('[data-testid="pnl-setting-cost_basis_method"]').text()).toContain('FIFO');
    expect(wrapper.get('[data-testid="pnl-setting-taxfree_after_period"]').text()).toContain('history.pnl.settings.taxfree_days');
    expect(wrapper.get('[data-testid="pnl-setting-include_crypto2crypto"]').text()).toContain('history.pnl.settings.yes');
    expect(wrapper.get('[data-testid="pnl-setting-include_gas_costs"]').text()).toContain('history.pnl.settings.yes');
    expect(wrapper.get('[data-testid="pnl-setting-include_fees_in_cost_basis"]').text()).toContain('history.pnl.settings.no');
    expect(wrapper.get('[data-testid="pnl-setting-eth_staking_taxable_after_withdrawal_enabled"]').text()).toContain('history.pnl.settings.yes');
    expect(wrapper.get('[data-testid="pnl-setting-treat_eth2_as_eth"]').text()).toContain('history.pnl.settings.no');

    const link = wrapper.getComponent(RouterLinkStub);
    expect(link.props('to')).toEqual({ name: '/settings/accounting/' });
  });

  it('should show disabled text when taxfreeAfterPeriod is null', () => {
    const wrapper = mountSection({ settings: makeSettings({ taxfreeAfterPeriod: null }) });

    expect(wrapper.get('[data-testid="pnl-setting-taxfree_after_period"]').text()).toContain('history.pnl.settings.disabled');
  });

  it('should expand applied rules by default when there are 15 or fewer rules and render scope, match, treatment, and PnL', () => {
    const wrapper = mountSection({ unruledEventsCount: 2 });

    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="pnl-rules-toggle"]').attributes('aria-expanded')).toBe('true');
    expect(wrapper.get('[data-testid="pnl-rules-summary"]').text()).toBe(
      'history.pnl.rules.summary::history.pnl.rules.summary_overrides::1, history.pnl.rules.summary_rules::3',
    );
    expect(wrapper.get('[data-testid="pnl-rules-unruled-note"]').text()).toBe('history.pnl.rules.unruled_note::2');

    const scopeChips = wrapper.findAll('[data-testid="pnl-rule-scope-chip"]').map(chip => chip.text());
    expect(scopeChips).toEqual([
      'history.pnl.rules.scope.default',
      'history.pnl.rules.scope.protocol',
      'history.pnl.rules.scope.event_override',
    ]);

    expect(wrapper.get('[data-testid="counterparty-display"]').text()).toBe('uniswap_v3');
    expect(wrapper.get('[data-testid="pnl-rule-override-events"]').text()).toBe('history.pnl.rules.event_id_single::4821');

    const treatmentCells = wrapper.findAll('[data-testid="pnl-rule-treatment-chips"]');
    expect(treatmentCells[0].text()).toContain('history.pnl.rules.treatment.taxable');
    expect(treatmentCells[0].text()).toContain('history.pnl.rules.treatment.cost_basis_pnl');
    expect(treatmentCells[0].text()).toContain('Swap');
    expect(treatmentCells[1].text()).toContain('history.pnl.rules.treatment.entire_spend');
    expect(treatmentCells[2].text()).toContain('history.pnl.rules.treatment.non_taxable');
    expect(treatmentCells[2].text()).toContain('Basis transfer');

    const pnlDisplays = wrapper.findAll('[data-testid="fiat-display"]');
    expect(pnlDisplays[0].text()).toBe('1200');
    expect(pnlDisplays[0].attributes('data-currency')).toBe('EUR');
    expect(pnlDisplays[0].attributes('data-pnl')).toBe('true');
  });

  it('should omit the unruled events note when unruledEventsCount is 0', () => {
    const wrapper = mountSection({ unruledEventsCount: 0 });

    expect(wrapper.find('[data-testid="pnl-rules-unruled-note"]').exists()).toBe(false);
  });

  it('should collapse applied rules by default when there are more than 15 rules and toggle open on click', async () => {
    const sixteenRules = Array.from({ length: 16 }, (_, idx) => makeRule({ identifier: idx + 1 }));
    const wrapper = mountSection({ appliedRules: sixteenRules });

    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-rules-toggle"]').attributes('aria-expanded')).toBe('false');

    await wrapper.get('[data-testid="pnl-rules-toggle"]').trigger('click');

    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="pnl-rules-toggle"]').attributes('aria-expanded')).toBe('true');
    expect(wrapper.findAll('[data-testid="pnl-rule-scope-chip"]')).toHaveLength(16);
  });

  it('should filter rules by All, Taxable, and Event Overrides', async () => {
    const wrapper = mountSection();

    expect(wrapper.findAll('[data-testid="pnl-rule-scope-chip"]')).toHaveLength(3);

    await wrapper.get('[data-testid="pnl-rules-filter-taxable"]').trigger('click');
    expect(wrapper.findAll('[data-testid="pnl-rule-scope-chip"]')).toHaveLength(2);

    await wrapper.get('[data-testid="pnl-rules-filter-overrides"]').trigger('click');
    const overrideChips = wrapper.findAll('[data-testid="pnl-rule-scope-chip"]');
    expect(overrideChips).toHaveLength(1);
    expect(overrideChips[0].text()).toBe('history.pnl.rules.scope.event_override');

    await wrapper.get('[data-testid="pnl-rules-filter-all"]').trigger('click');
    expect(wrapper.findAll('[data-testid="pnl-rule-scope-chip"]')).toHaveLength(3);
  });

  it('should format multi-event overrides using the plural event count label', () => {
    const wrapper = mountSection({
      appliedRules: [
        makeRule({
          eventIds: [10, 20, 30],
          identifier: 99,
          scope: PnlRuleScope.EVENT_OVERRIDE,
        }),
      ],
    });

    expect(wrapper.get('[data-testid="pnl-rule-override-events"]').text()).toBe('history.pnl.rules.event_ids_multiple::3');
  });
});
