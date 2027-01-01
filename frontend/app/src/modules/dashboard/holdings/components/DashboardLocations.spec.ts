import { bigNumberify } from '@rotki/common';
import { mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, nextTick, ref } from 'vue';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import DashboardLocations from '@/modules/dashboard/holdings/components/DashboardLocations.vue';
import { type LocationHolding, SourceKind } from '@/modules/dashboard/holdings/core/holdings-types';
import { mergeLocations } from '@/modules/dashboard/holdings/core/location-holdings';
import '@test/i18n';

const locations = ref<LocationHolding[]>([]);

vi.mock('@vueuse/core', async importOriginal => ({
  ...await importOriginal<typeof import('@vueuse/core')>(),
  useElementSize: (): object => ({ width: ref<number>(960) }),
}));

vi.mock('@/modules/dashboard/holdings/use-dashboard-holdings', () => ({
  useDashboardHoldings: vi.fn(() => ({ holdings: locations, summary: computed(() => undefined) })),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: vi.fn(() => ({ getBlockchainRedirectLink: vi.fn(), getChainName: vi.fn() })),
}));

vi.mock('@/modules/core/common/use-locations', () => ({ useLocations: vi.fn(() => ({ getLocationData: vi.fn() })) }));

const stubs = {
  LocationTile: { props: ['label', 'share'], template: '<div data-testid="tile" :data-share="share">{{ label }}</div>' },
  RuiCard: { template: '<div data-testid="dashboard-locations"><slot /></div>' },
  RuiSkeletonLoader: { template: '<div data-testid="tile-skeleton" />' },
};

function createWrapper(): VueWrapper<InstanceType<typeof DashboardLocations>> {
  return mount(DashboardLocations, { global: { stubs } });
}

describe('dashboardLocations', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    set(locations, []);
  });

  it('should wait for all parts of a location before linking to its combined balance', async () => {
    const manual = { kind: SourceKind.MANUAL, loading: false, location: 'kraken', value: bigNumberify(20) };
    const options = { locationOfChain: (): undefined => undefined };
    set(locations, mergeLocations([manual], options));
    const state = useBalanceRefreshState();
    state.settleCachedLoad(true);
    const wrapper = mount(DashboardLocations, {
      global: {
        stubs: {
          FiatDisplay: { props: ['value'], template: '<span>{{ value.toFixed() }}</span>' },
          LocationIcon: true,
          PercentageDisplay: true,
          RouterLink: { props: ['to'], template: '<a :href="to.name"><slot /></a>' },
          RuiCard: stubs.RuiCard,
        },
      },
    });

    expect(wrapper.text()).toContain('20');
    expect(wrapper.text()).toContain('dashboard.holdings.partial');
    expect(wrapper.find('a').exists()).toBe(false);
    expect(wrapper.find('percentage-display-stub').exists()).toBe(false);

    set(locations, mergeLocations([manual, { ...manual, kind: SourceKind.EXCHANGE, value: bigNumberify(100) }], options));
    state.settleFirstLoad();
    await nextTick();

    expect(wrapper.get('a').attributes('href')).toBe('/locations/[identifier]');
    expect(wrapper.get('a').text()).toContain('120');
    expect(wrapper.text()).not.toContain('dashboard.holdings.partial');
    expect(wrapper.find('percentage-display-stub').exists()).toBe(true);
  });

  it('should replace placeholders with known locations and wait for the total to show shares', async () => {
    const wrapper = createWrapper();
    set(locations, mergeLocations([
      { kind: SourceKind.MANUAL, loading: false, location: 'external', value: bigNumberify(50) },
    ], { locationOfChain: () => undefined }));
    await nextTick();

    expect(wrapper.get('[data-testid=tile]').text()).toBe('External');
    expect(wrapper.get('[data-testid=tile]').attributes('data-share')).toBeUndefined();
    useBalanceRefreshState().settleFirstLoad();
    await nextTick();
    expect(wrapper.get('[data-testid=tile]').attributes('data-share')).toBe('100.00');
  });

  it('should withhold every share while another location is still being priced', () => {
    useBalanceRefreshState().settleFirstLoad();
    set(locations, mergeLocations([
      { kind: SourceKind.MANUAL, loading: false, location: 'external', value: bigNumberify(50) },
      { kind: SourceKind.EXCHANGE, loading: true, location: 'kraken', value: bigNumberify(10) },
    ], { locationOfChain: () => undefined }));
    const wrapper = createWrapper();

    expect(wrapper.findAll('[data-testid=tile]')).toHaveLength(2);
    expect(wrapper.find('[data-share]').exists()).toBe(false);
  });

  it('should show skeleton tiles until the net worth has loaded', () => {
    const wrapper = createWrapper();

    expect(wrapper.find('[data-testid=dashboard-locations]').exists()).toBe(true);
    expect(wrapper.findAll('[data-testid=tile-skeleton]')).toHaveLength(1);
  });

  it('should hide the card once the load settles with no holdings', async () => {
    const wrapper = createWrapper();
    useBalanceRefreshState().settleFirstLoad();
    await nextTick();

    expect(wrapper.find('[data-testid=dashboard-locations]').exists()).toBe(false);
  });
});
