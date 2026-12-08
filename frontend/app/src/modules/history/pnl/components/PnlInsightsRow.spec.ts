import type { Ref } from 'vue';
import type { PnlBreakdownRow, PnlInsights, PnlTotals } from '@/modules/history/pnl/types';
import { BigNumber, Zero } from '@rotki/common';
import { makePnlBreakdownRow, makePnlTotals } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { RuiTooltipStub } from '@test/stubs/RuiTooltip';
import { mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OverlayMode } from '@/modules/history/balances/use-accounting-overlay';
import { HistoryEventFilterKeys } from '@/modules/history/events/history-event-filter-keys';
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

const baseTotals: PnlTotals = makePnlTotals({
  basisRemoved: BigNumber('1000'),
  disposalsTaxablePnl: BigNumber('300'),
  feesTaxablePnl: BigNumber('-10'),
  incomeTaxablePnl: BigNumber('10'),
  lotsConsumedCount: 3,
  numEvents: 4,
  proceeds: BigNumber('1300'),
  taxablePnl: BigNumber('300'),
  taxfreeLotsCount: 1,
  taxfreePnl: BigNumber('100'),
  totalPnl: BigNumber('400'),
});

const baseMonths: PnlBreakdownRow[] = [
  makePnlBreakdownRow({
    basisRemoved: BigNumber('500'),
    key: '2025-01',
    numEvents: 2,
    proceeds: BigNumber('900'),
    realizedPnl: BigNumber('300'),
    taxfreePnl: BigNumber('100'),
    totalPnl: BigNumber('400'),
  }),
  makePnlBreakdownRow({
    basisRemoved: BigNumber('200'),
    key: '2025-02',
    numEvents: 1,
    proceeds: BigNumber('100'),
    realizedPnl: BigNumber('-100'),
    taxfreePnl: Zero,
    totalPnl: BigNumber('-100'),
  }),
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
          RouterLink: RouterLinkStub,
          RuiIcon: RuiIconStub,
          RuiTooltip: RuiTooltipStub,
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

  it('should render positive and negative zero-baseline bars with hover tooltips', async () => {
    const wrapper = mountRow();

    const scrollContent = wrapper.get('[data-testid="pnl-chart-bars"] [data-testid="pnl-chart-scroll-content"]');
    expect(scrollContent.classes()).toEqual(expect.arrayContaining(['flex', 'flex-col', 'min-w-full', 'w-max']));

    const baseline = scrollContent.get('[data-testid="pnl-chart-zero-baseline"]');
    expect(baseline.classes()).toContain('top-1/2');
    expect(scrollContent.text()).toContain('Jan');
    expect(scrollContent.text()).toContain('Feb');

    const jan = scrollContent.get('[data-testid="pnl-chart-bar-2025-01"]');
    expect(jan.find('[data-testid="pnl-chart-bar-track"]').exists()).toBe(true);
    const janBar = jan.get('[data-testid="pnl-bar-positive"]');
    expect(janBar.attributes('style')).toContain('height: 100%');
    expect(jan.find('[data-testid="pnl-bar-negative"]').exists()).toBe(false);

    const feb = wrapper.get('[data-testid="pnl-chart-bar-2025-02"]');
    expect(feb.find('[data-testid="pnl-chart-bar-track"]').exists()).toBe(true);
    const febBar = feb.get('[data-testid="pnl-bar-negative"]');
    expect(febBar.attributes('style')).toContain('height: 25%');
    expect(feb.find('[data-testid="pnl-bar-positive"]').exists()).toBe(false);

    await jan.trigger('mouseover');
    expect(jan.text()).toContain('Jan 2025');
    expect(jan.text()).toContain('300');
    expect(jan.text()).toContain('100');
  });

  it('should render top gainer, largest loss, net fee PnL, and taxable split when tax-free PnL is non-zero', () => {
    const wrapper = mountRow();

    expect(wrapper.get('[data-testid="pnl-insight-top-gainer"]').text()).toContain('USDC');
    expect(wrapper.get('[data-testid="pnl-insight-top-gainer"]').text()).toContain('400');
    expect(wrapper.get('[data-testid="pnl-insight-largest-loss"]').text()).toContain('SOL');
    expect(wrapper.get('[data-testid="pnl-insight-largest-loss"]').text()).toContain('-100');
    expect(wrapper.get('[data-testid="pnl-insight-net-fee-pnl"]').text()).toContain('-10');
    expect(wrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(true);
  });

  it('should hide chart bars and taxable split and blur highlight asset chips in privacy mode', () => {
    set(mockShouldShowAmount, false);
    const wrapper = mountRow();

    expect(wrapper.find('[data-testid="pnl-chart-bars"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-chart-private"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-insight-top-gainer"] .blur').text()).toContain('USDC');
    expect(wrapper.get('[data-testid="pnl-insight-largest-loss"] .blur').text()).toContain('SOL');
  });

  it('should truncate long unresolved asset identifiers inside insight chips with full title tooltip', () => {
    const unresolvedId = 'eip155:1/erc20:0x1234567890abcdef1234567890abcdef12345678';
    const wrapper = mountRow({
      insights: {
        largestLoss: null,
        netFeePnl: Zero,
        topGainer: { asset: unresolvedId, totalPnl: BigNumber('250') },
      },
    });

    const chip = wrapper.get('[data-testid="pnl-insight-top-gainer"] [data-testid="pnl-insight-asset-chip"]');
    expect(chip.classes()).toContain('max-w-32');
    expect(chip.attributes('title')).toBe(unresolvedId);
    expect(chip.get('span').classes()).toContain('truncate');
  });

  it('should hide taxable split when tax-free PnL is zero and render dashes when no gainer or loss', () => {
    const wrapper = mountRow({
      byMonth: [],
      insights: {
        largestLoss: null,
        netFeePnl: Zero,
        topGainer: null,
      },
      totals: { ...baseTotals, taxfreePnl: Zero },
    });

    expect(wrapper.find('[data-testid="pnl-chart-empty"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-chart-zero-baseline"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-insight-top-gainer"]').text()).toContain('-');
    expect(wrapper.get('[data-testid="pnl-insight-largest-loss"]').text()).toContain('-');
    expect(wrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(false);
  });

  it('should hide taxable split when taxable and tax-free PnL have opposite signs but keep it when both are negative', () => {
    const oppositeWrapper = mountRow({
      totals: {
        ...baseTotals,
        taxablePnl: BigNumber('-9000'),
        taxfreePnl: BigNumber('1000'),
        totalPnl: BigNumber('-8000'),
      },
    });
    expect(oppositeWrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(false);

    const bothNegativeWrapper = mountRow({
      totals: {
        ...baseTotals,
        taxablePnl: BigNumber('-300'),
        taxfreePnl: BigNumber('-100'),
        totalPnl: BigNumber('-400'),
      },
    });
    expect(bothNegativeWrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(true);
  });

  it('should forward fromTimestamp and toTimestamp to monthly chart links', () => {
    const fromTimestamp = Math.floor(Date.UTC(2025, 0, 12) / 1000);
    const toTimestamp = Math.floor(Date.UTC(2025, 0, 25) / 1000);
    const wrapper = mountRow({ fromTimestamp, toTimestamp });

    const janLink = wrapper.get('[data-testid="pnl-chart-bar-2025-01"]').getComponent(RouterLinkStub);
    expect(janLink.props('to')).toEqual({
      name: '/history/events/',
      query: {
        [HistoryEventFilterKeys.END]: String(toTimestamp),
        [HistoryEventFilterKeys.START]: String(fromTimestamp),
        overlay: OverlayMode.COST_BASIS,
      },
    });
  });

  it('should re-emit select-year when a yearly chart bar is clicked', async () => {
    const months: PnlBreakdownRow[] = Array.from({ length: 25 }, (_, idx) => {
      const year = 2023 + Math.floor(idx / 12);
      const month = String((idx % 12) + 1).padStart(2, '0');
      return makePnlBreakdownRow({ key: `${year}-${month}`, realizedPnl: BigNumber('25') });
    });

    const wrapper = mountRow({ byMonth: months });

    await wrapper.get('[data-testid="pnl-chart-bar-2024"] button[data-testid="pnl-chart-bar-track"]').trigger('click');
    expect(wrapper.emitted('select-year')).toEqual([['2024']]);
  });
});
