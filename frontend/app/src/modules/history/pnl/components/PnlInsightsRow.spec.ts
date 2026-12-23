import type { PnlBreakdownRow, PnlInsights, PnlTotals } from '@/modules/history/pnl/types';
import { BigNumber, Zero } from '@rotki/common';
import { makePnlBreakdownRow, makePnlTotals } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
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
  NO_COLLECTION_RESOLVE: { collectionParent: false },
  useAssetInfoRetrieval: (): {
    getAssetInfo: (id: string, options?: { collectionParent?: boolean }) => { evmChain?: string; symbol: string } | undefined;
  } => ({
    getAssetInfo: (id: string, options?: { collectionParent?: boolean }): { evmChain?: string; symbol: string } | undefined => {
      if (id === 'eip155:1/erc20:0xA0b8' || id === 'eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48' || id === 'eip155:1/erc20:0x1111111111111111111111111111111111111111')
        return { evmChain: 'ethereum', symbol: 'USDC' };
      if (id === 'eip155:42161/erc20:0xaf88')
        return { evmChain: 'arbitrum_one', symbol: 'USDC' };
      if (id === 'eip155:1/erc20:0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2')
        return { evmChain: 'ethereum', symbol: options?.collectionParent === false ? 'WETH' : 'ETH' };
      if (id === 'ETH')
        return { symbol: 'ETH' };
      return undefined;
    },
  }),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): { getChainName: (chain: string) => string } => ({
    getChainName: (chain: string): string => {
      if (chain === 'ethereum')
        return 'Ethereum';
      if (chain === 'arbitrum_one')
        return 'Arbitrum One';
      return chain;
    },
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
    setActivePinia(createPinia());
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

  it('should offer gains and losses analysis only for a settled report', async () => {
    const wrapper = mountRow();
    expect(wrapper.text()).not.toContain('ai_assistant.pnl_drivers');
    await wrapper.setProps({ showAssistant: true });
    expect(wrapper.text()).toContain('ai_assistant.pnl_drivers');
  });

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

  it('should render top gainer, largest loss, net fee PnL, and taxable split in the key insights card', () => {
    const wrapper = mountRow();

    const keyInsights = wrapper.get('[data-testid="pnl-key-insights"]');
    expect(keyInsights.get('h2').classes()).toContain('text-base');
    expect(wrapper.get('[data-testid="pnl-insight-top-gainer"]').text()).toContain('USDC');
    expect(wrapper.get('[data-testid="pnl-insight-top-gainer"]').text()).toContain('400');
    expect(wrapper.get('[data-testid="pnl-insight-largest-loss"]').text()).toContain('SOL');
    expect(wrapper.get('[data-testid="pnl-insight-largest-loss"]').text()).toContain('-100');
    expect(wrapper.get('[data-testid="pnl-insight-net-fee-pnl"]').text()).toContain('-10');
    expect(wrapper.find('[data-testid="pnl-insight-tax-split"]').exists()).toBe(true);
  });

  it('should render exact token symbol instead of collection parent when WETH and ETH are both highlights', () => {
    const wrapper = mountRow({
      insights: {
        largestLoss: { asset: 'ETH', totalPnl: BigNumber('-5703.48') },
        netFeePnl: Zero,
        topGainer: { asset: 'eip155:1/erc20:0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2', totalPnl: BigNumber('1541.76') },
      },
    });

    const gainerChip = wrapper.get('[data-testid="pnl-insight-top-gainer"] [data-testid="pnl-insight-asset-chip"]');
    const lossChip = wrapper.get('[data-testid="pnl-insight-largest-loss"] [data-testid="pnl-insight-asset-chip"]');
    expect(gainerChip.text()).toBe('WETH');
    expect(lossChip.text()).toBe('ETH');
  });

  it('should disambiguate distinct assets that share the same token symbol with their chain names', () => {
    const wrapper = mountRow({
      insights: {
        largestLoss: { asset: 'eip155:42161/erc20:0xaf88', totalPnl: BigNumber('-50') },
        netFeePnl: Zero,
        topGainer: { asset: 'eip155:1/erc20:0xA0b8', totalPnl: BigNumber('120') },
      },
    });

    const gainerChip = wrapper.get('[data-testid="pnl-insight-top-gainer"] [data-testid="pnl-insight-asset-chip"]');
    const lossChip = wrapper.get('[data-testid="pnl-insight-largest-loss"] [data-testid="pnl-insight-asset-chip"]');
    expect(gainerChip.text()).toBe('USDC (Ethereum)');
    expect(gainerChip.attributes('title')).toBe('eip155:1/erc20:0xA0b8');
    expect(lossChip.text()).toBe('USDC (Arbitrum One)');
    expect(lossChip.attributes('title')).toBe('eip155:42161/erc20:0xaf88');
  });

  it('should disambiguate distinct tokens sharing a symbol on the same EVM chain with shortened addresses and raw asset ID tooltips', () => {
    const nativeUsdc = 'eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48';
    const cloneUsdc = 'eip155:1/erc20:0x1111111111111111111111111111111111111111';
    const wrapper = mountRow({
      insights: {
        largestLoss: { asset: cloneUsdc, totalPnl: BigNumber('-50') },
        netFeePnl: Zero,
        topGainer: { asset: nativeUsdc, totalPnl: BigNumber('120') },
      },
    });

    const gainerChip = wrapper.get('[data-testid="pnl-insight-top-gainer"] [data-testid="pnl-insight-asset-chip"]');
    const lossChip = wrapper.get('[data-testid="pnl-insight-largest-loss"] [data-testid="pnl-insight-asset-chip"]');
    expect(gainerChip.text()).toBe('USDC (0xA0b8…eB48)');
    expect(gainerChip.attributes('title')).toBe(nativeUsdc);
    expect(lossChip.text()).toBe('USDC (0x1111…1111)');
    expect(lossChip.attributes('title')).toBe(cloneUsdc);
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
