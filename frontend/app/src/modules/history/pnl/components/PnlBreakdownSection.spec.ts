import { BigNumber } from '@rotki/common';
import { makePnlBreakdownRow, makePnlTotals } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { assert, describe, expect, it, vi } from 'vitest';
import { defineComponent } from 'vue';
import PnlBreakdownSection from '@/modules/history/pnl/components/PnlBreakdownSection.vue';
import { type PnlBreakdowns, PnlEventCategory } from '@/modules/history/pnl/types';
import { createRuiPlugin } from '@/plugins/rui';

vi.mock('@/modules/assets/use-asset-info-retrieval', () => ({
  useAssetInfoRetrieval: (): { getAssetInfo: (id: string) => { name?: string; symbol?: string } | undefined } => ({
    getAssetInfo: (id: string): { name?: string; symbol?: string } | undefined => {
      if (id === 'eip155:1/erc20:0xA0b8')
        return { name: 'USD Coin', symbol: 'USDC' };
      return undefined;
    },
  }),
}));

vi.mock('@/modules/core/common/use-locations', () => ({
  useLocations: (): { getLocationData: (id: string) => { name: string } | undefined } => ({
    getLocationData: (id: string): { name: string } | undefined => {
      if (id === 'kraken')
        return { name: 'Kraken' };
      if (id === 'zzz_exchange')
        return { name: 'Alpha Exchange' };
      return undefined;
    },
  }),
}));

const AssetDetailsStub = defineComponent({
  name: 'AssetDetails',
  props: {
    asset: { required: true, type: String },
  },
  template: '<span data-testid="asset-details">{{ asset }}</span>',
});

const LocationIconStub = defineComponent({
  name: 'LocationIcon',
  props: {
    horizontal: { default: false, type: Boolean },
    item: { required: true, type: String },
    size: { default: undefined, type: String },
  },
  template: '<span data-testid="location-icon">{{ item }}</span>',
});

function makeBreakdowns(overrides: Partial<PnlBreakdowns> = {}): PnlBreakdowns {
  return {
    byAsset: [
      makePnlBreakdownRow({
        basisRemoved: new BigNumber('2000.25'),
        key: 'ETH',
        numEvents: 5,
        numUnpricedEvents: 1,
        proceeds: new BigNumber('3500.75'),
        realizedPnl: new BigNumber('1200.5'),
        taxfreePnl: new BigNumber('300'),
        totalPnl: new BigNumber('1500.5'),
      }),
    ],
    byCategory: [
      makePnlBreakdownRow({
        basisRemoved: new BigNumber('2000.25'),
        key: PnlEventCategory.DISPOSAL,
        numEvents: 4,
        numUnpricedEvents: 0,
        proceeds: new BigNumber('3100.75'),
        realizedPnl: new BigNumber('800.5'),
        taxfreePnl: new BigNumber('300'),
        totalPnl: new BigNumber('1100.5'),
      }),
      makePnlBreakdownRow({
        basisRemoved: new BigNumber('0'),
        key: PnlEventCategory.STAKING_REWARD,
        numEvents: 3,
        numUnpricedEvents: 2,
        proceeds: new BigNumber('400'),
        realizedPnl: new BigNumber('400'),
        taxfreePnl: new BigNumber('0'),
        totalPnl: new BigNumber('400'),
      }),
    ],
    byLocation: [
      makePnlBreakdownRow({
        basisRemoved: new BigNumber('500'),
        key: 'kraken',
        numEvents: 3,
        proceeds: new BigNumber('650'),
        realizedPnl: new BigNumber('150'),
        taxfreePnl: new BigNumber('0'),
        totalPnl: new BigNumber('150'),
      }),
    ],
    byMonth: [
      makePnlBreakdownRow({
        basisRemoved: new BigNumber('1000'),
        key: '2025-02',
        numEvents: 2,
        proceeds: new BigNumber('1250'),
        realizedPnl: new BigNumber('250'),
        taxfreePnl: new BigNumber('0'),
        totalPnl: new BigNumber('250'),
      }),
    ],
    ...overrides,
  };
}

function mountSection(props: Partial<InstanceType<typeof PnlBreakdownSection>['$props']> = {}): VueWrapper {
  return mount(PnlBreakdownSection, {
    global: {
      plugins: [createRuiPlugin({})],
      stubs: {
        AssetDetails: AssetDetailsStub,
        FiatDisplay: FiatDisplayStub,
        LocationIcon: LocationIconStub,
        RouterLink: RouterLinkStub,
        RuiIcon: RuiIconStub,
      },
    },
    props: {
      breakdowns: makeBreakdowns(),
      fromTimestamp: 1735689600, // 2025-01-01T00:00:00Z
      profitCurrency: 'USD',
      totals: makePnlTotals({
        basisRemoved: new BigNumber('2000.25'),
        numEvents: 6,
        proceeds: new BigNumber('3500.75'),
        taxablePnl: new BigNumber('1200.5'),
        taxfreePnl: new BigNumber('300'),
        totalPnl: new BigNumber('1500.5'),
      }),
      toTimestamp: 1767225599, // 2025-12-31T23:59:59Z
      ...props,
    },
  });
}

describe('pnlBreakdownSection', () => {
  it('should render By Category by default with category titles, descriptions, unpriced chip, and backend totals footer', () => {
    const wrapper = mountSection();

    expect(wrapper.text()).toContain('history.pnl.breakdown.categories.disposal.title');
    expect(wrapper.text()).toContain('history.pnl.breakdown.categories.disposal.description');
    expect(wrapper.text()).toContain('history.pnl.breakdown.categories.staking_reward.title');

    const unpricedChips = wrapper.findAll('[data-testid="pnl-breakdown-unpriced-chip"]');
    expect(unpricedChips).toHaveLength(1);
    expect(unpricedChips[0].text()).toBe('history.pnl.kpi.unpriced_count::2');

    // Footer renders backend totals directly (6 unique events, not row-summed 4+3=7)
    const totalRow = wrapper.get('[data-testid="pnl-breakdown-total-row"]');
    expect(totalRow.classes()).toContain('dark:bg-rui-grey-900');
    expect(totalRow.text()).toContain('common.total');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-events"]').text()).toBe('6');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-proceeds"]').text()).toBe('3500.75');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-cost-basis"]').text()).toBe('2000.25');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-taxfree"]').text()).toBe('300');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-taxable"]').text()).toBe('1200.5');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-pnl"]').text()).toBe('1500.5');

    const totalPnlDisplay = wrapper.get('[data-testid="pnl-breakdown-total-pnl"] [data-testid="fiat-display"]');
    expect(totalPnlDisplay.attributes('data-currency')).toBe('USD');
    expect(totalPnlDisplay.attributes('data-pnl')).toBe('true');

    const links = wrapper.findAllComponents(RouterLinkStub);
    expect(links).toHaveLength(1);
    expect(wrapper.findAll('[data-testid="pnl-breakdown-inspect-link"]')).toHaveLength(0);
    expect(wrapper.get('[data-testid="pnl-breakdown-inspect-all-link"]').text()).toContain(
      'history.pnl.breakdown.inspect_all_events',
    );
    expect(links[0].props('to')).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: '1735689600',
        overlay: 'cost_basis',
        toTimestamp: '1767225599',
      },
    });
  });

  it('should switch to By Asset and include singular asset query param in Events deep-link', async () => {
    const wrapper = mountSection();

    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');

    expect(wrapper.get('[data-testid="asset-details"]').text()).toBe('ETH');
    const link = wrapper.getComponent(RouterLinkStub);
    expect(link.props('to')).toEqual({
      name: '/history/events/',
      query: {
        asset: 'ETH',
        fromTimestamp: '1735689600',
        overlay: 'cost_basis',
        toTimestamp: '1767225599',
      },
    });
  });

  it('should switch to By Location and include location query param in Events deep-link', async () => {
    const wrapper = mountSection();

    await wrapper.get('[data-testid="pnl-breakdown-tab-location"]').trigger('click');

    expect(wrapper.get('[data-testid="location-icon"]').text()).toBe('kraken');
    const link = wrapper.getComponent(RouterLinkStub);
    expect(link.props('to')).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: '1735689600',
        location: 'kraken',
        overlay: 'cost_basis',
        toTimestamp: '1767225599',
      },
    });
  });

  it('should switch to By Month and clamp UTC month range to the active period in Events deep-link', async () => {
    const fromMidFeb = Math.floor(Date.UTC(2025, 1, 10, 0, 0, 0) / 1000);
    const toMidFeb = Math.floor(Date.UTC(2025, 1, 20, 23, 59, 59) / 1000);
    const wrapper = mountSection({ fromTimestamp: fromMidFeb, toTimestamp: toMidFeb });

    await wrapper.get('[data-testid="pnl-breakdown-tab-month"]').trigger('click');

    expect(wrapper.text()).toContain('February 2025');
    expect(wrapper.text()).toContain('2025-02');

    const link = wrapper.getComponent(RouterLinkStub);
    expect(link.props('to')).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: String(fromMidFeb),
        overlay: 'cost_basis',
        toTimestamp: String(toMidFeb),
      },
    });
  });

  it('should use the full UTC month boundaries when the report covers all time', async () => {
    const wrapper = mountSection({ fromTimestamp: undefined, toTimestamp: undefined });

    await wrapper.get('[data-testid="pnl-breakdown-tab-month"]').trigger('click');

    const link = wrapper.getComponent(RouterLinkStub);
    expect(link.props('to')).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: String(Math.floor(Date.UTC(2025, 1, 1, 0, 0, 0) / 1000)),
        overlay: 'cost_basis',
        toTimestamp: String(Math.floor(Date.UTC(2025, 2, 1, 0, 0, 0) / 1000) - 1),
      },
    });
  });

  it('should render all rows when a breakdown has more than 10 entries without pagination clipping', async () => {
    const twelveMonths = Array.from({ length: 12 }, (_, idx) =>
      makePnlBreakdownRow({ key: `2025-${String(idx + 1).padStart(2, '0')}`, numEvents: 1 }));
    const wrapper = mountSection({
      breakdowns: makeBreakdowns({ byMonth: twelveMonths }),
      totals: makePnlTotals({ numEvents: 12 }),
    });

    await wrapper.get('[data-testid="pnl-breakdown-tab-month"]').trigger('click');

    expect(wrapper.findAllComponents(RouterLinkStub)).toHaveLength(12);
    expect(wrapper.get('[data-testid="pnl-breakdown-total-events"]').text()).toBe('12');
  });

  it('should render unknown fallback month key once without a duplicate raw caption', async () => {
    const wrapper = mountSection({
      breakdowns: makeBreakdowns({
        byMonth: [
          makePnlBreakdownRow({ key: '2025-02', numEvents: 1 }),
          makePnlBreakdownRow({ key: 'unknown', numEvents: 1 }),
        ],
      }),
    });

    await wrapper.get('[data-testid="pnl-breakdown-tab-month"]').trigger('click');

    const rawKeys = wrapper.findAll('[data-testid="pnl-breakdown-month-raw-key"]');
    expect(rawKeys).toHaveLength(1);
    expect(rawKeys[0].text()).toBe('2025-02');
    expect(wrapper.text()).toContain('unknown');
  });

  it('should filter By Asset rows via the toolbar search while keeping footer anchored to backend totals', async () => {
    const wrapper = mountSection({
      breakdowns: makeBreakdowns({
        byAsset: [
          makePnlBreakdownRow({ key: 'ETH', realizedPnl: new BigNumber('1000'), totalPnl: new BigNumber('1000') }),
          makePnlBreakdownRow({ key: 'eip155:1/erc20:0xA0b8', realizedPnl: new BigNumber('200'), totalPnl: new BigNumber('200') }),
        ],
      }),
      totals: makePnlTotals({ numEvents: 6, totalPnl: new BigNumber('1200') }),
    });

    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');
    expect(wrapper.findAll('[data-testid="asset-details"]')).toHaveLength(2);
    expect(wrapper.get('[data-testid="pnl-breakdown-total-label"]').text()).toBe('common.total');
    expect(wrapper.find('[data-testid="pnl-breakdown-search-count"]').exists()).toBe(false);

    const searchInput = wrapper.get('[data-testid="pnl-breakdown-asset-search"] input');
    await searchInput.setValue('usdc');

    expect(wrapper.findAll('[data-testid="asset-details"]').map(el => el.text())).toEqual(['eip155:1/erc20:0xA0b8']);
    expect(wrapper.get('[data-testid="pnl-breakdown-total-label"]').text()).toBe('history.pnl.breakdown.period_total');
    expect(wrapper.get('[data-testid="pnl-breakdown-search-count"]').text()).toContain('history.pnl.breakdown.showing_count');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-events"]').text()).toBe('6');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-pnl"]').text()).toBe('1200');

    await searchInput.setValue('');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-label"]').text()).toBe('common.total');
    expect(wrapper.find('[data-testid="pnl-breakdown-search-count"]').exists()).toBe(false);
  });

  it('should sort By Asset by resolved symbol and By Category / By Location by visible labels', async () => {
    const wrapper = mountSection({
      breakdowns: makeBreakdowns({
        byAsset: [
          makePnlBreakdownRow({ key: 'ETH', numEvents: 1 }),
          makePnlBreakdownRow({ key: 'eip155:1/erc20:0xA0b8', numEvents: 1 }),
          makePnlBreakdownRow({ key: 'BTC', numEvents: 1 }),
        ],
        byCategory: [
          makePnlBreakdownRow({ key: PnlEventCategory.FEE, numEvents: 1 }),
          makePnlBreakdownRow({ key: PnlEventCategory.DISPOSAL, numEvents: 1 }),
          makePnlBreakdownRow({ key: 'ggg_custom', numEvents: 1 }),
        ],
        byLocation: [
          makePnlBreakdownRow({ key: 'kraken', numEvents: 1 }),
          makePnlBreakdownRow({ key: 'zzz_exchange', numEvents: 1 }),
        ],
      }),
    });

    // By Category: visible titles are "Ggg custom" < "history...disposal.title" < "history...fee.title"
    const categorySortButton = wrapper.findAll('thead button')[0];
    await categorySortButton.trigger('click');
    expect(wrapper.findAll('tbody tr td:first-child span:first-child').map(el => el.text())).toEqual([
      'Ggg custom',
      'history.pnl.breakdown.categories.disposal.title',
      'history.pnl.breakdown.categories.fee.title',
    ]);
    await categorySortButton.trigger('click');
    expect(wrapper.findAll('tbody tr td:first-child span:first-child').map(el => el.text())).toEqual([
      'history.pnl.breakdown.categories.fee.title',
      'history.pnl.breakdown.categories.disposal.title',
      'Ggg custom',
    ]);

    // By Asset: resolved symbols BTC < ETH < USDC (not raw identifier eip155:... between BTC and ETH)
    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');
    const assetSortButton = wrapper.findAll('thead button')[0];
    await assetSortButton.trigger('click');
    expect(wrapper.findAll('[data-testid="asset-details"]').map(el => el.text())).toEqual([
      'BTC',
      'ETH',
      'eip155:1/erc20:0xA0b8',
    ]);
    await assetSortButton.trigger('click');
    expect(wrapper.findAll('[data-testid="asset-details"]').map(el => el.text())).toEqual([
      'eip155:1/erc20:0xA0b8',
      'ETH',
      'BTC',
    ]);

    // By Location: resolved name "Alpha Exchange" < "Kraken" (not raw key "kraken" < "zzz_exchange")
    await wrapper.get('[data-testid="pnl-breakdown-tab-location"]').trigger('click');
    const locationSortButton = wrapper.findAll('thead button')[0];
    await locationSortButton.trigger('click');
    expect(wrapper.findAll('[data-testid="location-icon"]').map(el => el.text())).toEqual([
      'zzz_exchange',
      'kraken',
    ]);
  });

  it('should sort breakdown columns numerically when clicking sortable column headers', async () => {
    const wrapper = mountSection({
      breakdowns: makeBreakdowns({
        byAsset: [
          makePnlBreakdownRow({ key: 'AAA', numEvents: 10, realizedPnl: new BigNumber('-50'), totalPnl: new BigNumber('-50') }),
          makePnlBreakdownRow({ key: 'BBB', numEvents: 2, realizedPnl: new BigNumber('1000'), totalPnl: new BigNumber('1000') }),
          makePnlBreakdownRow({ key: 'CCC', numEvents: 5, realizedPnl: new BigNumber('200'), totalPnl: new BigNumber('200') }),
        ],
      }),
    });

    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');
    const sortButtons = wrapper.findAll('thead button');
    // Column 6 is Total PnL (key, numEvents, proceeds, basisRemoved, taxfreePnl, realizedPnl, totalPnl)
    await sortButtons[6].trigger('click');
    expect(wrapper.findAll('[data-testid="asset-details"]').map(el => el.text())).toEqual(['AAA', 'CCC', 'BBB']);

    await sortButtons[6].trigger('click');
    expect(wrapper.findAll('[data-testid="asset-details"]').map(el => el.text())).toEqual(['BBB', 'CCC', 'AAA']);
  });

  it('should paginate large By Asset breakdowns exceeding 25 rows', async () => {
    const thirtyAssets = Array.from({ length: 30 }, (_, idx) =>
      makePnlBreakdownRow({ key: `TOKEN_${String(idx + 1).padStart(2, '0')}`, numEvents: 1 }));
    const wrapper = mountSection({
      breakdowns: makeBreakdowns({ byAsset: thirtyAssets }),
      totals: makePnlTotals({ numEvents: 30 }),
    });

    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');

    expect(wrapper.findAll('[data-testid="asset-details"]')).toHaveLength(25);
    expect(wrapper.get('[data-testid="pnl-breakdown-total-label"]').text()).toBe('history.pnl.breakdown.period_total');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-events"]').text()).toBe('30');
  });

  it('should reset pagination to page 1 when breakdowns changes without clearing assetSearch', async () => {
    const periodOneAssets = Array.from({ length: 30 }, (_, idx) =>
      makePnlBreakdownRow({ key: `TOKEN_${String(idx + 1).padStart(2, '0')}`, numEvents: 1 }));
    const periodTwoAssets = Array.from({ length: 30 }, (_, idx) =>
      makePnlBreakdownRow({ key: `NEXT_${String(idx + 1).padStart(2, '0')}`, numEvents: 1 }));
    const wrapper = mountSection({
      breakdowns: makeBreakdowns({ byAsset: periodOneAssets }),
      totals: makePnlTotals({ numEvents: 30 }),
    });

    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');
    expect(wrapper.findAll('[data-testid="asset-details"]')).toHaveLength(25);
    expect(wrapper.findAll('[data-testid="asset-details"]')[0].text()).toBe('TOKEN_01');

    // Navigate to page 2
    await wrapper.get('[data-id="table-pagination-next"]').trigger('click');
    expect(wrapper.findAll('[data-testid="asset-details"]').map(el => el.text())).toEqual([
      'TOKEN_26',
      'TOKEN_27',
      'TOKEN_28',
      'TOKEN_29',
      'TOKEN_30',
    ]);

    // Switching reporting period updates breakdowns and must reset to page 1
    await wrapper.setProps({
      breakdowns: makeBreakdowns({ byAsset: periodTwoAssets }),
    });
    expect(wrapper.findAll('[data-testid="asset-details"]')).toHaveLength(25);
    expect(wrapper.findAll('[data-testid="asset-details"]')[0].text()).toBe('NEXT_01');

    // Active search is preserved across period switches
    const searchInput = wrapper.get('[data-testid="pnl-breakdown-asset-search"] input');
    await searchInput.setValue('NEXT_02');
    expect(wrapper.findAll('[data-testid="asset-details"]').map(el => el.text())).toEqual(['NEXT_02']);

    await wrapper.setProps({
      breakdowns: makeBreakdowns({
        byAsset: [
          makePnlBreakdownRow({ key: 'NEXT_01', numEvents: 1 }),
          makePnlBreakdownRow({ key: 'NEXT_02', numEvents: 2 }),
        ],
      }),
    });
    assert(searchInput.element instanceof HTMLInputElement);
    expect(searchInput.element.value).toBe('NEXT_02');
    expect(wrapper.findAll('[data-testid="asset-details"]').map(el => el.text())).toEqual(['NEXT_02']);
  });

  it('should omit the total footer row when the active breakdown has no rows', () => {
    const wrapper = mountSection({ breakdowns: makeBreakdowns({ byCategory: [] }) });

    expect(wrapper.find('[data-testid="pnl-breakdown-total-row"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-breakdown-empty"]').text()).toBe('history.pnl.breakdown.empty');
  });

  it('should show asset-specific empty message when By Asset search matches no rows', async () => {
    const wrapper = mountSection();

    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');
    const searchInput = wrapper.get('[data-testid="pnl-breakdown-asset-search"] input');
    await searchInput.setValue('NONEXISTENT');

    expect(wrapper.find('[data-testid="pnl-breakdown-total-row"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-breakdown-empty"]').text()).toBe('history.pnl.breakdown.empty_search');
  });
});
