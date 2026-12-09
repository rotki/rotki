import type { PnlBreakdownRow, PnlInsights, PnlTotals } from '@/modules/history/pnl/types';
import { BigNumber, Zero } from '@rotki/common';
import { makePnlBreakdownRow, makePnlTotals } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, type Ref } from 'vue';
import PnlInsightsRow from '@/modules/history/pnl/components/PnlInsightsRow.vue';

const { mockShouldShowAmount } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return { mockShouldShowAmount: ref<boolean>(true) };
});

vi.mock('@/modules/assets/amount-display', () => ({
  useAmountDisplaySettings: (): { shouldShowAmount: Ref<boolean> } => ({
    shouldShowAmount: mockShouldShowAmount,
  }),
}));

vi.mock('@/modules/assets/use-asset-info-retrieval', () => ({
  useAssetInfoRetrieval: (): { getAssetInfo: (id: string) => { symbol: string } | undefined } => ({
    getAssetInfo: (id: string) => (id === 'eip155:1/erc20:0xA0b8' ? { symbol: 'USDC' } : undefined),
  }),
}));

const PnlMonthlyChartStub = defineComponent({
  emits: ['select-year'],
  name: 'PnlMonthlyChart',
  props: {
    byMonth: { required: true, type: Array },
    fromTimestamp: { default: undefined, type: Number },
    profitCurrency: { required: true, type: String },
    shouldShowAmount: { required: true, type: Boolean },
    toTimestamp: { default: undefined, type: Number },
  },
  template: '<button type="button" data-testid="pnl-monthly-chart-stub" @click="$emit(\'select-year\', \'2024\')" />',
});

const baseTotals: PnlTotals = makePnlTotals({
  taxablePnl: BigNumber('300'),
  taxfreePnl: BigNumber('100'),
  totalPnl: BigNumber('400'),
});

const baseMonths: PnlBreakdownRow[] = [
  makePnlBreakdownRow({ key: '2025-01', realizedPnl: BigNumber('300'), taxfreePnl: BigNumber('100') }),
];

describe('pnl insights row', () => {
  beforeEach(() => {
    set(mockShouldShowAmount, true);
  });

  function mountRow(props: {
    byMonth?: PnlBreakdownRow[];
    fromTimestamp?: number;
    insights?: PnlInsights;
    toTimestamp?: number;
    totals?: PnlTotals;
  } = {}): VueWrapper {
    return mount(PnlInsightsRow, {
      global: {
        stubs: {
          FiatDisplay: FiatDisplayStub,
          PnlMonthlyChart: PnlMonthlyChartStub,
        },
      },
      props: {
        byMonth: baseMonths,
        insights: {
          largestLoss: { asset: 'SOL', totalPnl: BigNumber('-100') },
          netFeePnl: BigNumber('-10'),
          topGainer: { asset: 'eip155:1/erc20:0xA0b8', totalPnl: BigNumber('400') },
        },
        profitCurrency: 'USD',
        totals: baseTotals,
        ...props,
      },
    });
  }

  it('should forward chart props to PnlMonthlyChart and re-emit select-year', async () => {
    const wrapper = mountRow({ fromTimestamp: 1735689600, toTimestamp: 1767225599 });

    const chart = wrapper.getComponent(PnlMonthlyChartStub);
    expect(chart.props()).toEqual({
      byMonth: baseMonths,
      fromTimestamp: 1735689600,
      profitCurrency: 'USD',
      shouldShowAmount: true,
      toTimestamp: 1767225599,
    });

    await wrapper.get('[data-testid="pnl-monthly-chart-stub"]').trigger('click');
    expect(wrapper.emitted('select-year')).toEqual([['2024']]);
  });

  it('should render top gainer, largest loss, net fee PnL, and taxable split with aligned compact card layout', () => {
    const wrapper = mountRow();

    const keyInsights = wrapper.get('[data-testid="pnl-key-insights"]');
    expect(keyInsights.classes()).toContain('self-start');
    expect(keyInsights.get('h2').classes()).toContain('text-base');
    expect(wrapper.get('[data-testid="pnl-insight-top-gainer"]').text()).toContain('USDC');
    expect(wrapper.get('[data-testid="pnl-insight-top-gainer"]').text()).toContain('400');
    expect(wrapper.get('[data-testid="pnl-insight-largest-loss"]').text()).toContain('SOL');
    expect(wrapper.get('[data-testid="pnl-insight-largest-loss"]').text()).toContain('-100');
    expect(wrapper.get('[data-testid="pnl-insight-net-fee-pnl"]').text()).toContain('-10');
    expect(wrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(true);
  });

  it('should preserve full unresolved asset identifier as chip title tooltip', () => {
    const unresolvedId = 'eip155:1/erc20:0x1234567890abcdef1234567890abcdef12345678';
    const wrapper = mountRow({
      insights: {
        largestLoss: null,
        netFeePnl: Zero,
        topGainer: { asset: unresolvedId, totalPnl: BigNumber('250') },
      },
    });

    const chip = wrapper.get('[data-testid="pnl-insight-top-gainer"] [data-testid="pnl-insight-asset-chip"]');
    expect(chip.attributes('title')).toBe(unresolvedId);
    expect(chip.text()).toContain(unresolvedId);
  });

  it('should hide taxable split, blur highlight chips, and pass shouldShowAmount false in privacy mode', () => {
    set(mockShouldShowAmount, false);
    const wrapper = mountRow();

    expect(wrapper.getComponent(PnlMonthlyChartStub).props('shouldShowAmount')).toBe(false);
    expect(wrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-insight-top-gainer"] [data-testid="pnl-insight-asset-chip"]').classes()).toContain('blur');
    expect(wrapper.get('[data-testid="pnl-insight-largest-loss"] [data-testid="pnl-insight-asset-chip"]').classes()).toContain('blur');
  });

  it('should render dashes for missing highlights and show taxable split only for positive tax-free gains', () => {
    const emptyWrapper = mountRow({
      insights: { largestLoss: null, netFeePnl: Zero, topGainer: null },
      totals: { ...baseTotals, taxfreePnl: Zero },
    });
    expect(emptyWrapper.get('[data-testid="pnl-insight-top-gainer"]').text()).toContain('-');
    expect(emptyWrapper.get('[data-testid="pnl-insight-largest-loss"]').text()).toContain('-');
    expect(emptyWrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(false);

    const oppositeWrapper = mountRow({
      totals: { ...baseTotals, taxablePnl: BigNumber('-9000'), taxfreePnl: BigNumber('1000'), totalPnl: BigNumber('-8000') },
    });
    expect(oppositeWrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(false);

    const taxfreeOnlyLossWrapper = mountRow({
      totals: { ...baseTotals, taxablePnl: Zero, taxfreePnl: BigNumber('-60'), totalPnl: BigNumber('-60') },
    });
    expect(taxfreeOnlyLossWrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(false);

    const bothNegativeWrapper = mountRow({
      totals: { ...baseTotals, taxablePnl: BigNumber('-300'), taxfreePnl: BigNumber('-100'), totalPnl: BigNumber('-400') },
    });
    expect(bothNegativeWrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(false);

    const taxfreeOnlyGainWrapper = mountRow({
      totals: { ...baseTotals, taxablePnl: Zero, taxfreePnl: BigNumber('100'), totalPnl: BigNumber('100') },
    });
    expect(taxfreeOnlyGainWrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(true);
  });
});
