import { BigNumber } from '@rotki/common';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import { defineComponent } from 'vue';
import PnlBreakdownSection from '@/modules/history/pnl/components/PnlBreakdownSection.vue';
import { type PnlBreakdownRow, type PnlBreakdowns, PnlEventCategory } from '@/modules/history/pnl/types';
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

const RouterLinkStub = defineComponent({
  name: 'RouterLink',
  props: {
    to: { required: true, type: [String, Object] },
  },
  template: '<a data-testid="router-link"><slot /></a>',
});

function makeRow(overrides: Partial<PnlBreakdownRow> & { key: string }): PnlBreakdownRow {
  return {
    basisRemoved: new BigNumber('100'),
    numEvents: 2,
    numUnpricedEvents: 0,
    proceeds: new BigNumber('150'),
    realizedPnl: new BigNumber('50'),
    taxfreePnl: new BigNumber('0'),
    totalPnl: new BigNumber('50'),
    ...overrides,
  };
}

function makeBreakdowns(overrides: Partial<PnlBreakdowns> = {}): PnlBreakdowns {
  return {
    byAsset: [
      makeRow({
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
      makeRow({
        basisRemoved: new BigNumber('2000.25'),
        key: PnlEventCategory.DISPOSAL,
        numEvents: 4,
        numUnpricedEvents: 0,
        proceeds: new BigNumber('3100.75'),
        realizedPnl: new BigNumber('800.5'),
        taxfreePnl: new BigNumber('300'),
        totalPnl: new BigNumber('1100.5'),
      }),
      makeRow({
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
      makeRow({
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
      makeRow({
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
      toTimestamp: 1767225599, // 2025-12-31T23:59:59Z
      ...props,
    },
  });
}

describe('pnlBreakdownSection', () => {
  it('should render By Category by default with category titles, descriptions, unpriced chip, and exact summed total footer', () => {
    const wrapper = mountSection();

    expect(wrapper.text()).toContain('history.pnl.breakdown.categories.disposal.title');
    expect(wrapper.text()).toContain('history.pnl.breakdown.categories.disposal.description');
    expect(wrapper.text()).toContain('history.pnl.breakdown.categories.staking_reward.title');

    const unpricedChips = wrapper.findAll('[data-testid="pnl-breakdown-unpriced-chip"]');
    expect(unpricedChips).toHaveLength(1);
    expect(unpricedChips[0].text()).toBe('history.pnl.breakdown.unpriced_count::2');

    expect(wrapper.get('[data-testid="pnl-breakdown-total-events"]').text()).toBe('7');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-proceeds"]').text()).toBe('3500.75');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-cost-basis"]').text()).toBe('2000.25');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-taxfree"]').text()).toBe('300');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-taxable"]').text()).toBe('1200.5');
    expect(wrapper.get('[data-testid="pnl-breakdown-total-pnl"]').text()).toBe('1500.5');

    const totalPnlDisplay = wrapper.get('[data-testid="pnl-breakdown-total-pnl"] [data-testid="fiat-display"]');
    expect(totalPnlDisplay.attributes('data-currency')).toBe('USD');
    expect(totalPnlDisplay.attributes('data-pnl')).toBe('true');

    const links = wrapper.findAllComponents(RouterLinkStub);
    expect(links).toHaveLength(2);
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
      makeRow({ key: `2025-${String(idx + 1).padStart(2, '0')}`, numEvents: 1 }));
    const wrapper = mountSection({ breakdowns: makeBreakdowns({ byMonth: twelveMonths }) });

    await wrapper.get('[data-testid="pnl-breakdown-tab-month"]').trigger('click');

    expect(wrapper.findAllComponents(RouterLinkStub)).toHaveLength(12);
    expect(wrapper.get('[data-testid="pnl-breakdown-total-events"]').text()).toBe('12');
  });

  it('should omit the total footer row when the active breakdown has no rows', () => {
    const wrapper = mountSection({ breakdowns: makeBreakdowns({ byCategory: [] }) });

    expect(wrapper.find('[data-testid="pnl-breakdown-total-row"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-breakdown-empty"]').text()).toBe('history.pnl.breakdown.empty');
  });
});
