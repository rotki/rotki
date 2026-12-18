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

const AccountingSettingsDisplayStub = defineComponent({
  name: 'AccountingSettingsDisplay',
  props: {
    accountingSettings: { required: true, type: Object },
    subtitle: { default: undefined, type: String },
    testIdPrefix: { default: undefined, type: String },
  },
  template: '<div><slot name="header-action" /></div>',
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
        AccountingSettingsDisplay: AccountingSettingsDisplayStub,
        CounterpartyDisplay: CounterpartyDisplayStub,
        FiatDisplay: FiatDisplayStub,
        RouterLink: RouterLinkStub,
        RuiIcon: RuiIconStub,
      },
    },
    props: {
      appliedRules: makeSampleRules(),
      periodKey: '2025',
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
  it('should pass mapped accounting settings to AccountingSettingsDisplay and render the edit link', () => {
    const wrapper = mountSection();

    const settingsDisplay = wrapper.getComponent(AccountingSettingsDisplayStub);
    expect(settingsDisplay.props('accountingSettings')).toEqual({
      costBasisMethod: 'fifo',
      ethStakingTaxableAfterWithdrawalEnabled: true,
      includeCrypto2crypto: true,
      includeFeesInCostBasis: false,
      includeGasCosts: true,
      negativeBalanceDustThreshold: new BigNumber('0.0001'),
      profitCurrency: 'EUR',
      taxfreeAfterPeriod: 365 * 86400,
      treatEth2AsEth: false,
    });
    expect(settingsDisplay.props('subtitle')).toBe('history.pnl.rules.settings_subtitle');

    const link = wrapper.getComponent(RouterLinkStub);
    expect(link.props('to')).toEqual({ name: '/settings/accounting/' });

    const disabledWrapper = mountSection({ disabled: true });
    expect(disabledWrapper.findComponent(RouterLinkStub).exists()).toBe(false);
    const disabledLink = disabledWrapper.get('[data-testid="pnl-edit-rules-settings-link"]');
    expect(disabledLink.attributes('role')).toBe('link');
    expect(disabledLink.attributes('aria-disabled')).toBe('true');
    expect(disabledLink.attributes('tabindex')).toBeUndefined();
  });

  it('should expand applied rules by default when 15 or fewer and render scope, match, treatment, and PnL', () => {
    const wrapper = mountSection({ unruledEventsCount: 2 });

    expect(wrapper.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(true);
    const toggle = wrapper.get('h2 > button[data-testid="pnl-rules-toggle"]');
    expect(toggle.attributes('aria-expanded')).toBe('true');
    expect(wrapper.find('button h2').exists()).toBe(false);
    expect(wrapper.get('h2').classes()).toContain('text-base');
    expect(wrapper.get('[data-testid="pnl-rules-summary"]').text()).toBe(
      'history.pnl.rules.summary::history.pnl.rules.summary_overrides::1, history.pnl.rules.summary_rules::3',
    );
    expect(wrapper.get('[data-testid="pnl-rules-unruled-note"]').text()).toBe('history.pnl.rules.unruled_note::2');

    expect(wrapper.findAll('[data-testid="pnl-rule-scope-chip"]').map(chip => chip.text())).toEqual([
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

  it('should conditionally show unruled and incomplete attribution notes and format multi-event overrides', () => {
    const completeWrapper = mountSection({ rulesAttributionComplete: true, unruledEventsCount: 0 });
    expect(completeWrapper.find('[data-testid="pnl-rules-unruled-note"]').exists()).toBe(false);
    expect(completeWrapper.find('[data-testid="pnl-rules-incomplete-note"]').exists()).toBe(false);

    const incompleteWrapper = mountSection({
      appliedRules: [
        makePnlAppliedRule({
          eventIds: [10, 20, 30],
          identifier: 99,
          scope: PnlRuleScope.EVENT_OVERRIDE,
        }),
      ],
      rulesAttributionComplete: false,
    });
    expect(incompleteWrapper.get('[data-testid="pnl-rules-incomplete-note"]').text()).toBe(
      'history.pnl.rules.attribution_incomplete_note',
    );
    expect(incompleteWrapper.get('[data-testid="pnl-rule-override-events"]').text()).toBe(
      'history.pnl.rules.event_ids_multiple::3',
    );
  });

  it.each([makeSampleRules(), []].map(appliedRules => ({ appliedRules })))(
    'should open unmatched events from the report even with $appliedRules.length applied rules',
    async ({ appliedRules }) => {
      const wrapper = mountSection({ appliedRules, canReviewUnruled: true, unruledEventsCount: 2 });
      const button = wrapper.get('[data-testid="pnl-rules-review-unruled"]');
      expect(button.text()).toBe('history.pnl.unruled.review_count::2');
      await button.trigger('click');
      expect(wrapper.emitted('review-unruled')).toEqual([[]]);

      await wrapper.setProps({ disabled: true });
      expect(button.attributes('disabled')).toBeDefined();
      await button.trigger('click');
      expect(wrapper.emitted('review-unruled')).toHaveLength(1);
    },
  );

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

  it('should hide applied rules on empty periods and show a compact bar without tabs or table when realized events have no applied rules', () => {
    const emptyPeriod = mountSection({ appliedRules: [], hasRealizedEvents: false });
    expect(emptyPeriod.find('[data-testid="pnl-applied-rules-card"]').exists()).toBe(false);
    expect(emptyPeriod.find('[data-testid="pnl-applied-rules-empty"]').exists()).toBe(false);
    expect(emptyPeriod.find('[data-testid="pnl-rules-filters"]').exists()).toBe(false);
    expect(emptyPeriod.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(false);

    const nonEmptyNoRules = mountSection({
      appliedRules: [],
      hasRealizedEvents: true,
      rulesAttributionComplete: false,
      unruledEventsCount: 3,
    });
    expect(nonEmptyNoRules.find('[data-testid="pnl-applied-rules-card"]').exists()).toBe(false);
    expect(nonEmptyNoRules.find('[data-testid="pnl-rules-filters"]').exists()).toBe(false);
    expect(nonEmptyNoRules.find('[data-testid="pnl-applied-rules-table"]').exists()).toBe(false);
    const compactEmpty = nonEmptyNoRules.get('[data-testid="pnl-applied-rules-empty"]');
    expect(compactEmpty.get('h2').classes()).toContain('text-base');
    expect(compactEmpty.get('[data-testid="pnl-rules-empty"]').text()).toBe('history.pnl.rules.empty');
    expect(compactEmpty.get('[data-testid="pnl-rules-unruled-note"]').text()).toBe('history.pnl.rules.unruled_note::3');
    expect(compactEmpty.get('[data-testid="pnl-rules-incomplete-note"]').text()).toBe('history.pnl.rules.attribution_incomplete_note');
  });
});
