import type { PnlHealth, PnlTotals } from '@/modules/history/pnl/types';
import { BigNumber, Zero } from '@rotki/common';
import { makePnlTotals } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import { IssueKind } from '@/modules/history/data-issues/constants';
import PnlKpiCards from '@/modules/history/pnl/components/PnlKpiCards.vue';

function makeCardTotals(overrides: Partial<PnlTotals> = {}): PnlTotals {
  return makePnlTotals({
    basisRemoved: BigNumber('1000'),
    disposalsTaxablePnl: BigNumber('400'),
    feesTaxablePnl: Zero,
    incomeTaxablePnl: BigNumber('50'),
    lotsConsumedCount: 5,
    numEvents: 7,
    proceeds: BigNumber('1450'),
    taxablePnl: BigNumber('450'),
    taxfreeLotsCount: 2,
    taxfreePnl: BigNumber('120'),
    totalPnl: BigNumber('570'),
    ...overrides,
  });
}

describe('pnl kpi cards', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  function mountCards(
    totals: PnlTotals,
    taxfreeAfterPeriod: number | null = 31536000,
    openDataIssues?: PnlHealth['openDataIssues'],
  ): VueWrapper {
    return mount(PnlKpiCards, {
      global: {
        stubs: {
          FiatDisplay: FiatDisplayStub,
        },
      },
      props: {
        openDataIssues,
        profitCurrency: 'EUR',
        taxfreeAfterPeriod,
        totals,
      },
    });
  }

  it('should render all four KPI headlines in a 2-across mobile grid with non-orphaning subtext', () => {
    const wrapper = mountCards(makeCardTotals());

    expect(wrapper.get('[data-testid="pnl-kpi-cards"]').classes()).toContain('grid-cols-2');
    expect(wrapper.get('[data-testid="pnl-kpi-taxable-value"]').text()).toBe('450');
    expect(wrapper.get('[data-testid="pnl-kpi-taxable-value"]').attributes('data-currency')).toBe('EUR');
    expect(wrapper.get('[data-testid="pnl-kpi-taxfree-value"]').text()).toBe('120');
    expect(wrapper.get('[data-testid="pnl-kpi-total-value"]').text()).toBe('570');
    expect(wrapper.get('[data-testid="pnl-kpi-events-value"]').text()).toBe('7');
    expect(wrapper.find('[data-testid="pnl-kpi-priced-ok"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-kpi-missing-basis-count"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-kpi-open-issues"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-kpi-fees-subtext"]').exists()).toBe(false);

    const taxfreeSpans = wrapper.findAll('[data-testid="pnl-kpi-taxfree-subtext"] > span');
    expect(taxfreeSpans.map(span => span.text())).toEqual([
      'history.pnl.kpi.taxfree_threshold::365',
      'history.pnl.kpi.taxfree_long_term_lots::2',
    ]);
    for (const span of taxfreeSpans)
      expect(span.classes()).toContain('whitespace-nowrap');
  });

  it('should reconcile the deferred loss in the report currency only when positive', () => {
    const wrapper = mountCards(makeCardTotals({ superficialLoss: BigNumber(60) }), null);
    const loss = wrapper.get('[data-testid="pnl-kpi-superficial-loss"]');
    expect(loss.text()).toContain('cost_basis_overlay.superficial_loss');
    expect(loss.text()).toContain('60');
    expect(loss.get('[data-currency]').attributes('data-currency')).toBe('EUR');
    expect(mountCards(makeCardTotals({ superficialLoss: Zero })).find('[data-testid="pnl-kpi-superficial-loss"]').exists()).toBe(false);
    expect(mountCards(makeCardTotals()).find('[data-testid="pnl-kpi-superficial-loss"]').exists()).toBe(false);
  });

  it('should group the digits of large event counts', () => {
    const wrapper = mountCards(makeCardTotals({ numEvents: 76743 }));

    expect(wrapper.get('[data-testid="pnl-kpi-events-value"]').text()).toBe('76,743');
  });

  it('should show fees subtext, disabled tax-free state, unpriced warning, and open data issues warning when present', () => {
    const wrapper = mountCards(
      makeCardTotals({
        feesTaxablePnl: BigNumber('-15.5'),
        numUnpricedEvents: 3,
      }),
      null,
      { byKind: { [IssueKind.MISSING_PRICE]: 2 }, total: 2 },
    );

    expect(wrapper.find('[data-testid="pnl-kpi-fees-subtext"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="pnl-kpi-taxfree-subtext"]').text()).toBe('history.pnl.kpi.taxfree_disabled');
    expect(wrapper.find('[data-testid="pnl-kpi-priced-ok"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-kpi-unpriced-count"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-kpi-missing-basis-count"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-kpi-open-issues"]').text()).toBe('history.pnl.kpi.open_issues_count::2');

    const pricedWithOtherIssue = mountCards(
      makeCardTotals(),
      31536000,
      { byKind: { [IssueKind.NEGATIVE_BALANCE]: 1 }, total: 1 },
    );
    expect(pricedWithOtherIssue.find('[data-testid="pnl-kpi-priced-ok"]').exists()).toBe(true);
    expect(pricedWithOtherIssue.find('[data-testid="pnl-kpi-missing-basis-count"]').exists()).toBe(false);
    expect(pricedWithOtherIssue.get('[data-testid="pnl-kpi-open-issues"]').text()).toBe('history.pnl.kpi.open_issues_count::1');
  });

  it('should replace the green 100% priced badge with a missing cost basis warning when missing-basis issues are open', () => {
    const missingBasisOnly = mountCards(
      makeCardTotals(),
      31536000,
      { byKind: { [IssueKind.MISSING_COST_BASIS]: 1 }, total: 1 },
    );

    expect(missingBasisOnly.find('[data-testid="pnl-kpi-priced-ok"]').exists()).toBe(false);
    expect(missingBasisOnly.get('[data-testid="pnl-kpi-missing-basis-count"]').text()).toBe(
      'history.pnl.kpi.missing_basis_count::1',
    );
    expect(missingBasisOnly.find('[data-testid="pnl-kpi-open-issues"]').exists()).toBe(false);

    const missingBasisWithOtherIssues = mountCards(
      makeCardTotals({ numUnpricedEvents: 2 }),
      31536000,
      { byKind: { [IssueKind.MISSING_COST_BASIS]: 1, [IssueKind.NEGATIVE_BALANCE]: 2 }, total: 3 },
    );

    expect(missingBasisWithOtherIssues.find('[data-testid="pnl-kpi-priced-ok"]').exists()).toBe(false);
    expect(missingBasisWithOtherIssues.get('[data-testid="pnl-kpi-unpriced-count"]').text()).toBe(
      'history.pnl.kpi.unpriced_count::2',
    );
    expect(missingBasisWithOtherIssues.get('[data-testid="pnl-kpi-missing-basis-count"]').text()).toBe(
      'history.pnl.kpi.missing_basis_count::1',
    );
    expect(missingBasisWithOtherIssues.get('[data-testid="pnl-kpi-open-issues"]').text()).toBe(
      'history.pnl.kpi.open_issues_count::3',
    );
  });
});
