import type { PnlTotals } from '@/modules/history/pnl/types';
import { BigNumber, Zero } from '@rotki/common';
import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import { defineComponent } from 'vue';
import PnlKpiCards from '@/modules/history/pnl/components/PnlKpiCards.vue';

const FiatDisplayStub = defineComponent({
  name: 'FiatDisplay',
  props: {
    currency: { default: '', type: String },
    pnl: { default: false, type: Boolean },
    value: { default: undefined, type: Object },
  },
  template: '<span :data-currency="currency" :data-pnl="String(pnl)">{{ value?.toString() }}</span>',
});

function makeTotals(overrides: Partial<PnlTotals> = {}): PnlTotals {
  return {
    basisRemoved: BigNumber('1000'),
    disposalsTaxablePnl: BigNumber('400'),
    feesTaxablePnl: Zero,
    incomeTaxablePnl: BigNumber('50'),
    lotsConsumedCount: 5,
    numEvents: 7,
    numUnpricedEvents: 0,
    proceeds: BigNumber('1450'),
    taxablePnl: BigNumber('450'),
    taxfreeLotsCount: 2,
    taxfreePnl: BigNumber('120'),
    totalPnl: BigNumber('570'),
    ...overrides,
  };
}

describe('pnl kpi cards', () => {
  function mountCards(totals: PnlTotals, taxfreeAfterPeriod: number | null = 31536000): VueWrapper {
    return mount(PnlKpiCards, {
      global: {
        stubs: {
          FiatDisplay: FiatDisplayStub,
        },
      },
      props: {
        profitCurrency: 'EUR',
        taxfreeAfterPeriod,
        totals,
      },
    });
  }

  it('should render all four KPI headlines in the report currency', () => {
    const wrapper = mountCards(makeTotals());

    expect(wrapper.get('[data-testid="pnl-kpi-taxable-value"]').text()).toBe('450');
    expect(wrapper.get('[data-testid="pnl-kpi-taxable-value"]').attributes('data-currency')).toBe('EUR');
    expect(wrapper.get('[data-testid="pnl-kpi-taxfree-value"]').text()).toBe('120');
    expect(wrapper.get('[data-testid="pnl-kpi-total-value"]').text()).toBe('570');
    expect(wrapper.get('[data-testid="pnl-kpi-events-value"]').text()).toBe('7');
    expect(wrapper.find('[data-testid="pnl-kpi-priced-ok"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-kpi-fees-subtext"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-kpi-taxfree-subtext"]').text()).toBe('history.pnl.kpi.taxfree_threshold::2, 365');
  });

  it('should show fees subtext, disabled tax-free state, and unpriced warning when present', () => {
    const wrapper = mountCards(
      makeTotals({
        feesTaxablePnl: BigNumber('-15.5'),
        numUnpricedEvents: 3,
      }),
      null,
    );

    expect(wrapper.find('[data-testid="pnl-kpi-fees-subtext"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="pnl-kpi-taxfree-subtext"]').text()).toBe('history.pnl.kpi.taxfree_disabled');
    expect(wrapper.find('[data-testid="pnl-kpi-priced-ok"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-kpi-unpriced-count"]').exists()).toBe(true);
  });
});
