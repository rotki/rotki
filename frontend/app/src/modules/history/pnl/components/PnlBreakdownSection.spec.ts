import { BigNumber } from '@rotki/common';
import { RuiMenuSelect } from '@rotki/ui-library';
import { makePnlBreakdownRow, makePnlTotals } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent } from 'vue';
import { PnlBreakdownTab } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import PnlBreakdownSection from '@/modules/history/pnl/components/PnlBreakdownSection.vue';
import { type PnlBreakdowns, PnlEventCategory } from '@/modules/history/pnl/types';
import { createRuiPlugin } from '@/plugins/rui';

const { localeRef, mockT } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  const { mockT: echoT } = await import('@test/i18n');
  return {
    localeRef: ref<string>(''),
    mockT: echoT,
  };
});

vi.mock('vue-i18n', () => ({
  createI18n: (): object => ({}),
  useI18n: (): { locale: typeof localeRef; t: typeof mockT; te: typeof mockT } => ({
    locale: localeRef,
    t: mockT,
    te: mockT,
  }),
}));

vi.mock('@/modules/assets/use-asset-info-retrieval', () => ({
  NO_COLLECTION_RESOLVE: { collectionParent: false },
  useAssetInfoRetrieval: (): {
    getAssetInfo: (id: string, options?: { collectionParent?: boolean }) => { name?: string; symbol?: string } | undefined;
  } => ({
    getAssetInfo: (id: string, options?: { collectionParent?: boolean }): { name?: string; symbol?: string } | undefined => {
      if (id === 'eip155:1/erc20:0xA0b8')
        return { name: 'USD Coin', symbol: 'USDC' };
      if (id === 'eip155:1/erc20:0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2') {
        return options?.collectionParent === false
          ? { name: 'Wrapped Ether', symbol: 'WETH' }
          : { name: 'Ethereum', symbol: 'ETH' };
      }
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
      fromTimestamp: 1735689600,
      profitCurrency: 'USD',
      totals: makePnlTotals({
        basisRemoved: new BigNumber('2000.25'),
        numEvents: 6,
        proceeds: new BigNumber('3500.75'),
        taxablePnl: new BigNumber('1200.5'),
        taxfreePnl: new BigNumber('300'),
        totalPnl: new BigNumber('1500.5'),
      }),
      toTimestamp: 1767225599,
      ...props,
    },
  });
}

describe('pnlBreakdownSection', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    set(localeRef, '');
  });

  it('should render By Category by default with category metadata, unpriced chip, backend totals footer, and inspect-all link', () => {
    const wrapper = mountSection();

    expect(wrapper.text()).toContain('history.pnl.breakdown.categories.disposal.title');
    expect(wrapper.text()).toContain('history.pnl.breakdown.categories.disposal.description');
    expect(wrapper.text()).toContain('history.pnl.breakdown.categories.staking_reward.title');

    const unpricedChips = wrapper.findAll('[data-testid="pnl-breakdown-unpriced-chip"]');
    expect(unpricedChips).toHaveLength(1);
    expect(unpricedChips[0].text()).toBe('history.pnl.kpi.unpriced_count::2');

    // Footer renders backend totals directly (6 unique events, not row-summed 4+3=7)
    expect(wrapper.get('[data-testid="pnl-breakdown-total-label"]').text()).toBe('common.total');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-events"]').text()).toContain('6');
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
        inclusiveEndSecond: 'true',
        overlay: 'cost_basis',
        toTimestamp: '1767225599',
      },
    });
  });

  it('should switch between Asset, Location, and Month tabs with per-row inspect deep-links and fallback month labels', async () => {
    const wrapper = mountSection({
      breakdowns: makeBreakdowns({
        byMonth: [
          makePnlBreakdownRow({ key: '2025-02', numEvents: 2 }),
          makePnlBreakdownRow({ key: 'unknown', numEvents: 1 }),
        ],
      }),
    });

    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');
    expect(wrapper.get('[data-testid="asset-details"]').text()).toBe('ETH');
    expect(wrapper.getComponent(RouterLinkStub).props('to')).toEqual({
      name: '/history/events/',
      query: {
        asset: 'ETH',
        fromTimestamp: '1735689600',
        inclusiveEndSecond: 'true',
        overlay: 'cost_basis',
        toTimestamp: '1767225599',
      },
    });

    await wrapper.get('[data-testid="pnl-breakdown-tab-location"]').trigger('click');
    expect(wrapper.get('[data-testid="location-icon"]').text()).toBe('kraken');
    expect(wrapper.getComponent(RouterLinkStub).props('to')).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: '1735689600',
        inclusiveEndSecond: 'true',
        location: 'kraken',
        overlay: 'cost_basis',
        toTimestamp: '1767225599',
      },
    });

    await wrapper.get('[data-testid="pnl-breakdown-tab-month"]').trigger('click');
    expect(wrapper.text()).toContain('February 2025');
    expect(wrapper.text()).toContain('unknown');
    const rawKeys = wrapper.findAll('[data-testid="pnl-breakdown-month-raw-key"]');
    expect(rawKeys).toHaveLength(1);
    expect(rawKeys[0].text()).toBe('2025-02');
    expect(wrapper.findAllComponents(RouterLinkStub)[0].props('to')).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: String(Math.floor(Date.UTC(2025, 1, 1) / 1000)),
        inclusiveEndSecond: 'true',
        overlay: 'cost_basis',
        toTimestamp: String(Math.floor(Date.UTC(2025, 2, 1) / 1000) - 1),
      },
    });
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
    expect(wrapper.get('[data-testid="pnl-breakdown-total-events"]').text()).toContain('6');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-pnl"]').text()).toBe('1200');

    await searchInput.setValue('NONEXISTENT');
    expect(wrapper.find('[data-testid="pnl-breakdown-total-row"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-breakdown-empty"]').text()).toBe('history.pnl.breakdown.empty_search');

    await searchInput.setValue('');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-label"]').text()).toBe('common.total');
    expect(wrapper.find('[data-testid="pnl-breakdown-search-count"]').exists()).toBe(false);
  });

  it('should sort By Category, By Asset, and By Location by visible resolved sortLabel', async () => {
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

    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');
    const assetSortButton = wrapper.findAll('thead button')[0];
    await assetSortButton.trigger('click');
    expect(wrapper.findAll('[data-testid="asset-details"]').map(el => el.text())).toEqual([
      'BTC',
      'ETH',
      'eip155:1/erc20:0xA0b8',
    ]);

    await wrapper.get('[data-testid="pnl-breakdown-tab-location"]').trigger('click');
    const locationSortButton = wrapper.findAll('thead button')[0];
    await locationSortButton.trigger('click');
    expect(wrapper.findAll('[data-testid="location-icon"]').map(el => el.text())).toEqual([
      'zzz_exchange',
      'kraken',
    ]);
  });

  it('should render up to 25 rows without clipping, paginate larger sets, and reset page on period switch without clearing search', async () => {
    const twelveMonths = Array.from({ length: 12 }, (_, idx) =>
      makePnlBreakdownRow({ key: `2025-${String(idx + 1).padStart(2, '0')}`, numEvents: 1 }));
    const periodOneAssets = Array.from({ length: 30 }, (_, idx) =>
      makePnlBreakdownRow({ key: `TOKEN_${String(idx + 1).padStart(2, '0')}`, numEvents: 1 }));
    const periodTwoAssets = Array.from({ length: 30 }, (_, idx) =>
      makePnlBreakdownRow({ key: `NEXT_${String(idx + 1).padStart(2, '0')}`, numEvents: 1 }));

    const wrapper = mountSection({
      breakdowns: makeBreakdowns({ byAsset: periodOneAssets, byMonth: twelveMonths }),
      totals: makePnlTotals({ numEvents: 30 }),
    });

    await wrapper.get('[data-testid="pnl-breakdown-tab-month"]').trigger('click');
    expect(wrapper.findAll('[data-testid="pnl-breakdown-inspect-link"]')).toHaveLength(12);
    expect(wrapper.get('[data-testid="pnl-breakdown-total-label"]').text()).toBe('common.total');

    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');
    expect(wrapper.findAll('[data-testid="asset-details"]')).toHaveLength(25);
    expect(wrapper.get('[data-testid="pnl-breakdown-total-label"]').text()).toBe('history.pnl.breakdown.period_total');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-events"]').text()).toContain('30');

    await wrapper.get('[data-id="table-pagination-next"]').trigger('click');
    expect(wrapper.findAll('[data-testid="asset-details"]').map(el => el.text())).toEqual([
      'TOKEN_26',
      'TOKEN_27',
      'TOKEN_28',
      'TOKEN_29',
      'TOKEN_30',
    ]);

    await wrapper.setProps({ breakdowns: makeBreakdowns({ byAsset: periodTwoAssets }) });
    expect(wrapper.findAll('[data-testid="asset-details"]')).toHaveLength(25);
    expect(wrapper.findAll('[data-testid="asset-details"]')[0].text()).toBe('NEXT_01');

    const searchInput = wrapper.get('[data-testid="pnl-breakdown-asset-search"] input');
    await searchInput.setValue('NEXT_02');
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

  it('should match wrapped tokens by their own symbol instead of collection parent when searching By Asset', async () => {
    const wethId = 'eip155:1/erc20:0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2';
    const wrapper = mountSection({
      breakdowns: makeBreakdowns({
        byAsset: [
          makePnlBreakdownRow({ key: 'ETH', numEvents: 2 }),
          makePnlBreakdownRow({ key: wethId, numEvents: 3 }),
        ],
      }),
    });

    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');
    await wrapper.get('[data-testid="pnl-breakdown-asset-search"] input').setValue('WETH');
    expect(wrapper.findAll('[data-testid="asset-details"]').map(el => el.text())).toEqual([wethId]);
  });

  it('should omit the total footer row when the active breakdown has no rows', () => {
    const wrapper = mountSection({ breakdowns: makeBreakdowns({ byCategory: [] }) });

    expect(wrapper.find('[data-testid="pnl-breakdown-total-row"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-breakdown-empty"]').text()).toBe('history.pnl.breakdown.empty');
  });

  it('should switch tabs via the mobile menu select, format months in the active locale, and keep table headers wrappable', async () => {
    set(localeRef, 'de');
    const wrapper = mountSection();

    const headerCells = wrapper.findAll('thead th');
    expect(headerCells.length).toBeGreaterThan(0);
    for (const cell of headerCells)
      expect(cell.classes()).not.toContain('whitespace-nowrap');

    const mobileSelect = wrapper.getComponent(RuiMenuSelect);
    expect(mobileSelect.attributes('data-testid')).toBe('pnl-breakdown-tab-select');

    mobileSelect.vm.$emit('update:modelValue', PnlBreakdownTab.MONTH);
    await wrapper.vm.$nextTick();

    expect(wrapper.text()).toContain('Februar 2025'); // spellchecker:disable-line
    expect(wrapper.get('[data-testid="pnl-breakdown-month-raw-key"]').text()).toBe('2025-02');
  });

  it('should disable inspect links for pointer and keyboard activation while updating', async () => {
    const wrapper = mountSection({ disabled: true });

    expect(wrapper.findAllComponents(RouterLinkStub)).toHaveLength(0);
    const inspectAll = wrapper.get('[data-testid="pnl-breakdown-inspect-all-link"]');
    expect(inspectAll.attributes('role')).toBe('link');
    expect(inspectAll.attributes('aria-disabled')).toBe('true');
    expect(inspectAll.attributes('tabindex')).toBeUndefined();

    await wrapper.get('[data-testid="pnl-breakdown-tab-asset"]').trigger('click');
    expect(wrapper.findAllComponents(RouterLinkStub)).toHaveLength(0);
    const rowInspect = wrapper.get('[data-testid="pnl-breakdown-inspect-link"]');
    expect(rowInspect.attributes('role')).toBe('link');
    expect(rowInspect.attributes('aria-disabled')).toBe('true');
    expect(rowInspect.attributes('tabindex')).toBeUndefined();
  });
});
