import { BigNumber } from '@rotki/common';
import { makePnlAppliedRule, makePnlSettings } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import { defineComponent } from 'vue';
import PnlRulesAndSettingsSection from '@/modules/history/pnl/components/PnlRulesAndSettingsSection.vue';
import { type PnlAppliedRule, PnlRuleScope } from '@/modules/history/pnl/types';
import { AccountingTreatment } from '@/modules/settings/types/accounting';
import { createRuiPlugin } from '@/plugins/rui';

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

function makeSampleRules(): PnlAppliedRule[] {
  return [
    makePnlAppliedRule({
      accountingTreatment: AccountingTreatment.SWAP,
      identifier: 1,
      matchedEvents: 5,
      pnlImpact: new BigNumber('1200'),
      scope: PnlRuleScope.DEFAULT,
      taxable: true,
    }),
    makePnlAppliedRule({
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
    makePnlAppliedRule({
      accountingTreatment: AccountingTreatment.BASIS_TRANSFER,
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
      rulesAttributionComplete: true,
      settings: makePnlSettings({
        ethStakingTaxableAfterWithdrawalEnabled: true,
        includeFeesInCostBasis: false,
        mainCurrency: 'EUR',
        taxfreeAfterPeriod: 365 * 86400,
      }),
      unruledEventsCount: 0,
      ...props,
    },
  });
}

describe('pnlRulesAndSettingsSection', () => {
  it('should render accounting settings via AccountingSettingsDisplay and the accounting settings link', () => {
    const wrapper = mountSection();

    expect(wrapper.get('[data-testid="pnl-setting-profit_currency"]').text()).toContain('EUR');
    expect(wrapper.get('[data-testid="pnl-setting-cost_basis_method"]').text()).toContain('FIFO');
    expect(wrapper.get('[data-testid="pnl-setting-taxfree_after_period"]').text()).toContain('account_settings_display.days::365');
    expect(wrapper.get('[data-testid="pnl-setting-include_crypto2crypto"]').text()).toContain('account_settings_display.yes');
    expect(wrapper.get('[data-testid="pnl-setting-include_gas_costs"]').text()).toContain('account_settings_display.yes');
    expect(wrapper.get('[data-testid="pnl-setting-include_fees_in_cost_basis"]').text()).toContain('account_settings_display.no');
    expect(wrapper.get('[data-testid="pnl-setting-eth_staking_taxable_after_withdrawal_enabled"]').text()).toContain('account_settings_display.yes');
    expect(wrapper.get('[data-testid="pnl-setting-treat_eth2_as_eth"]').text()).toContain('account_settings_display.no');
    expect(wrapper.get('[data-testid="pnl-setting-negative_balance_dust_threshold"]').text()).toContain('0.0001');

    const link = wrapper.getComponent(RouterLinkStub);
    expect(link.props('to')).toEqual({ name: '/settings/accounting/' });
  });

  it('should show disabled state when taxfreeAfterPeriod is null', () => {
    const wrapper = mountSection({ settings: makePnlSettings({ taxfreeAfterPeriod: null }) });

    expect(wrapper.get('[data-testid="pnl-setting-taxfree_after_period"]').text()).toContain('account_settings_display.no');
  });

  it('should expand applied rules by default when there are 15 or fewer rules and render scope, match, treatment, and PnL', () => {
    const wrapper = mountSection({ unruledEventsCount: 2 });

    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="pnl-rules-toggle"]').attributes('aria-expanded')).toBe('true');
    expect(wrapper.get('[data-testid="pnl-rules-summary"]').text()).toBe(
      'history.pnl.rules.summary::history.pnl.rules.summary_overrides::1, history.pnl.rules.summary_rules::3',
    );
    const unruledNote = wrapper.get('[data-testid="pnl-rules-unruled-note"]');
    expect(unruledNote.text()).toBe('history.pnl.rules.unruled_note::2');
    expect(unruledNote.classes()).toContain('text-rui-warning');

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

  it('should omit the unruled events and incomplete attribution notes when unruledEventsCount is 0 and attribution is complete', () => {
    const wrapper = mountSection({ rulesAttributionComplete: true, unruledEventsCount: 0 });

    expect(wrapper.find('[data-testid="pnl-rules-unruled-note"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-rules-incomplete-note"]').exists()).toBe(false);
  });

  it('should show an incomplete attribution note when rulesAttributionComplete is false', () => {
    const wrapper = mountSection({ rulesAttributionComplete: false });

    expect(wrapper.get('[data-testid="pnl-rules-incomplete-note"]').text()).toBe(
      'history.pnl.rules.attribution_incomplete_note',
    );
  });

  it('should collapse applied rules by default when there are more than 15 rules and toggle open on click', async () => {
    const sixteenRules = Array.from({ length: 16 }, (_, idx) => makePnlAppliedRule({ identifier: idx + 1 }));
    const wrapper = mountSection({ appliedRules: sixteenRules });

    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-rules-toggle"]').attributes('aria-expanded')).toBe('false');

    await wrapper.get('[data-testid="pnl-rules-toggle"]').trigger('click');

    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="pnl-rules-toggle"]').attributes('aria-expanded')).toBe('true');
    expect(wrapper.findAll('[data-testid="pnl-rule-scope-chip"]')).toHaveLength(16);
  });

  it('should reset expansion state when appliedRules changes across period switches', async () => {
    const wrapper = mountSection({ appliedRules: makeSampleRules() });
    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(true);

    const sixteenRules = Array.from({ length: 16 }, (_, idx) => makePnlAppliedRule({ identifier: idx + 1 }));
    await wrapper.setProps({ appliedRules: sixteenRules });

    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-rules-toggle"]').attributes('aria-expanded')).toBe('false');

    // Manually expand, then switch to another period with <= 15 rules and back to > 15 rules
    await wrapper.get('[data-testid="pnl-rules-toggle"]').trigger('click');
    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(true);

    const twentyRules = Array.from({ length: 20 }, (_, idx) => makePnlAppliedRule({ identifier: idx + 100 }));
    await wrapper.setProps({ appliedRules: twentyRules });
    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(false);
  });

  it('should reset activeFilter to All when appliedRules changes across period switches', async () => {
    const wrapper = mountSection();

    await wrapper.get('[data-testid="pnl-rules-filter-overrides"]').trigger('click');
    expect(wrapper.findAll('[data-testid="pnl-rule-scope-chip"]')).toHaveLength(1);

    await wrapper.setProps({
      appliedRules: [
        makePnlAppliedRule({ identifier: 10, scope: PnlRuleScope.DEFAULT }),
        makePnlAppliedRule({ identifier: 11, scope: PnlRuleScope.PROTOCOL }),
      ],
    });

    expect(wrapper.findAll('[data-testid="pnl-rule-scope-chip"]')).toHaveLength(2);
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
        makePnlAppliedRule({
          eventIds: [10, 20, 30],
          identifier: 99,
          scope: PnlRuleScope.EVENT_OVERRIDE,
        }),
      ],
    });

    expect(wrapper.get('[data-testid="pnl-rule-override-events"]').text()).toBe('history.pnl.rules.event_ids_multiple::3');
  });

  it('should sort applied rules numerically by Matched Events and PnL Impact and reset sort when appliedRules changes', async () => {
    const wrapper = mountSection({
      appliedRules: [
        makePnlAppliedRule({
          eventType: 'trade',
          identifier: 1,
          matchedEvents: 10,
          pnlImpact: new BigNumber('200'),
          scope: PnlRuleScope.DEFAULT,
        }),
        makePnlAppliedRule({
          eventType: 'spend',
          identifier: 2,
          matchedEvents: 2,
          pnlImpact: new BigNumber('1200'),
          scope: PnlRuleScope.PROTOCOL,
        }),
        makePnlAppliedRule({
          eventType: 'transfer',
          identifier: 3,
          matchedEvents: 1,
          pnlImpact: new BigNumber('-42.25'),
          scope: PnlRuleScope.EVENT_OVERRIDE,
        }),
      ],
    });

    const sortButtons = wrapper.findAll('thead button');
    expect(sortButtons).toHaveLength(2);

    // Sort by Matched Events: ascending (1, 2, 10 numerically, not lexicographic 1, 10, 2)
    await sortButtons[0].trigger('click');
    expect(wrapper.findAll('[data-testid="fiat-display"]').map(el => el.text())).toEqual(['-42.25', '1200', '200']);

    // Sort by Matched Events: descending (10, 2, 1)
    await sortButtons[0].trigger('click');
    expect(wrapper.findAll('[data-testid="fiat-display"]').map(el => el.text())).toEqual(['200', '1200', '-42.25']);

    // Sort by PnL Impact: ascending (-42.25, 200, 1200 numerically, not lexicographic -42.25, 1200, 200)
    await sortButtons[1].trigger('click');
    expect(wrapper.findAll('[data-testid="fiat-display"]').map(el => el.text())).toEqual(['-42.25', '200', '1200']);

    // Sort by PnL Impact: descending (1200, 200, -42.25)
    await sortButtons[1].trigger('click');
    expect(wrapper.findAll('[data-testid="fiat-display"]').map(el => el.text())).toEqual(['1200', '200', '-42.25']);

    // Switching period replaces appliedRules and resets sort to the natural input order
    await wrapper.setProps({
      appliedRules: [
        makePnlAppliedRule({ identifier: 10, matchedEvents: 5, pnlImpact: new BigNumber('10') }),
        makePnlAppliedRule({ identifier: 11, matchedEvents: 2, pnlImpact: new BigNumber('500') }),
      ],
    });
    expect(wrapper.findAll('[data-testid="fiat-display"]').map(el => el.text())).toEqual(['10', '500']);
  });

  it('should preserve expansion, activeFilter, and sort when appliedRules updates on the same periodKey and reset them when periodKey changes', async () => {
    const makeSixteenRules = (firstMatched: number, firstPnl: string, secondMatched: number, secondPnl: string): PnlAppliedRule[] => [
      makePnlAppliedRule({
        identifier: 1,
        matchedEvents: firstMatched,
        pnlImpact: new BigNumber(firstPnl),
        scope: PnlRuleScope.DEFAULT,
        taxable: true,
      }),
      makePnlAppliedRule({
        identifier: 2,
        matchedEvents: secondMatched,
        pnlImpact: new BigNumber(secondPnl),
        scope: PnlRuleScope.PROTOCOL,
        taxable: true,
      }),
      ...Array.from({ length: 14 }, (_, idx) => makePnlAppliedRule({
        identifier: idx + 3,
        matchedEvents: 1,
        pnlImpact: new BigNumber('0'),
        scope: PnlRuleScope.DEFAULT,
        taxable: false,
      })),
    ];

    const wrapper = mountSection({
      appliedRules: makeSixteenRules(10, '200', 2, '1200'),
      periodKey: '2025',
    });

    // > 15 rules starts collapsed; expand, filter to Taxable, and sort by Matched Events ascending
    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(false);
    await wrapper.get('[data-testid="pnl-rules-toggle"]').trigger('click');
    await wrapper.get('[data-testid="pnl-rules-filter-taxable"]').trigger('click');

    const sortButtons = wrapper.findAll('thead button');
    await sortButtons[0].trigger('click');
    expect(wrapper.findAll('[data-testid="fiat-display"]').map(el => el.text())).toEqual(['1200', '200']);

    // Background reload on the same periodKey preserves userExpanded, activeFilter, and sort
    await wrapper.setProps({
      appliedRules: makeSixteenRules(12, '250', 3, '1300'),
      periodKey: '2025',
    });

    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="pnl-rules-toggle"]').attributes('aria-expanded')).toBe('true');
    expect(wrapper.findAll('[data-testid="pnl-rule-scope-chip"]')).toHaveLength(2);
    expect(wrapper.findAll('[data-testid="fiat-display"]').map(el => el.text())).toEqual(['1300', '250']);

    // Switching periodKey resets userExpanded, activeFilter, and sort
    await wrapper.setProps({
      appliedRules: makeSixteenRules(10, '50', 2, '500'),
      periodKey: '2024',
    });

    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-rules-toggle"]').attributes('aria-expanded')).toBe('false');

    await wrapper.get('[data-testid="pnl-rules-toggle"]').trigger('click');
    expect(wrapper.findAll('[data-testid="pnl-rule-scope-chip"]')).toHaveLength(16);
    expect(wrapper.findAll('[data-testid="fiat-display"]').slice(0, 2).map(el => el.text())).toEqual(['50', '500']);
  });
});
