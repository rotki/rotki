import type { NetValueChartData } from '@/modules/dashboard/graph/types';
import { bigNumberify } from '@rotki/common';
import { server } from '@test/setup-files/server';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { http, HttpResponse } from 'msw';
import { createPinia, setActivePinia, storeToRefs } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import { useRouter } from 'vue-router';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import { setupDayjs } from '@/modules/core/common/data/date';
import OverallBalances from '@/modules/dashboard/OverallBalances.vue';
import { usePremiumStore } from '@/modules/premium/use-premium-store';
import { useStatisticsStore } from '@/modules/statistics/use-statistics-store';

const state = vi.hoisted((): { chart: NetValueChartData | undefined; loading: boolean; netWorthLoading: boolean } => ({ chart: undefined, loading: false, netWorthLoading: false }));
const { mockFetchNetValue } = vi.hoisted(() => ({ mockFetchNetValue: vi.fn() }));

vi.mock('@/modules/statistics/use-statistics-data-fetching', () => ({
  useStatisticsDataFetching: vi.fn(() => ({ fetchNetValue: mockFetchNetValue })),
}));

vi.mock('@/modules/balances/use-balance-loading', async () => {
  const { computed: createComputed } = await import('vue');
  return {
    useBalancesLoading: vi.fn(() => ({
      loadingBlockchainBalances: createComputed<boolean>(() => state.loading),
    })),
  };
});

vi.mock('@/modules/dashboard/use-net-worth-loading', async () => {
  const { computed: createComputed } = await import('vue');
  return {
    useNetWorthLoading: vi.fn(() => createComputed<boolean>(() => state.netWorthLoading)),
  };
});

vi.mock('@/modules/statistics/use-statistics-store', async () => {
  const { defineStore } = await import('pinia');
  const { ref: createRef } = await import('vue');
  const emptyNetValue: NetValueChartData = { data: [], snapshotCount: 0, times: [] };
  return {
    useStatisticsStore: defineStore('statistics', () => {
      const totalNetWorth = createRef(bigNumberify('1500.5'));
      const netValueError = createRef<string | undefined>(undefined);
      const getNetValue = vi.fn(() => state.chart ?? emptyNetValue);
      return { getNetValue, netValueError, totalNetWorth };
    }),
  };
});

describe('overallBalances', () => {
  let wrapper: VueWrapper<InstanceType<typeof OverallBalances>>;

  const netWorthSelector = '[data-testid=overall-balances-net-worth] [data-testid=fiat-display]';
  const skeletonSelector = '[data-testid=overall-balances-net-worth-loading]';
  const deltaSkeletonSelector = '[data-testid=overall-balances-delta-loading]';
  const deltaSelector = '[data-testid=overall-balances-delta]';

  function createWrapper(): VueWrapper<InstanceType<typeof OverallBalances>> {
    return mount(OverallBalances, {
      global: {
        stubs: {
          FiatDisplay: {
            props: { value: { required: true, type: Object } },
            template: '<span data-testid="fiat-display">{{ value.toString() }}</span>',
          },
          AssetsBySource: true,
          BalanceViewPicker: true,
          ChainsUpdatedCaption: true,
          HistoricalNetWorthChart: true,
          DashboardRefresh: true,
          NetValueRateStatus: true,
          NetWorthChart: true,
          SnapshotActionButton: true,
          TimeframeSelector: true,
        },
      },
    });
  }

  beforeEach(() => {
    setActivePinia(createPinia());
    useBalanceRefreshState().settleFirstLoad();
    state.chart = undefined;
    state.loading = false;
    state.netWorthLoading = false;
    vi.clearAllMocks();
  });

  afterEach(async () => {
    wrapper?.unmount();
    await useRouter().replace({ query: {} });
  });

  it('should switch from snapshots to the historical graph after the last holding is sold', async () => {
    setupDayjs();
    set(storeToRefs(usePremiumStore()).premium, true);
    server.use(http.post(`${process.env.VITE_BACKEND_URL}/api/1/balances/historical/current`, () => HttpResponse.json({
      message: '',
      result: { entries: [], has_history: true, processing_required: false, stale: false },
    })));
    wrapper = createWrapper();
    expect(wrapper.findComponent({ name: 'NetWorthChart' }).exists()).toBe(true);
    expect(wrapper.findComponent({ name: 'NetValueRateStatus' }).exists()).toBe(true);
    expect(wrapper.findComponent({ name: 'SnapshotActionButton' }).exists()).toBe(true);
    expect(wrapper.text()).toContain('balance_view.chart_live');

    set(storeToRefs(useStatisticsStore()).netValueError, 'snapshot error');
    await useRouter().replace({ query: { view: 'history' } });
    await vi.waitFor(() => {
      expect(wrapper.getComponent({ name: 'HistoricalNetWorthChart' }).props('startingDate')).toEqual(expect.any(Number));
    });
    expect(wrapper.findComponent({ name: 'NetWorthChart' }).exists()).toBe(false);
    expect(wrapper.findComponent({ name: 'NetValueRateStatus' }).exists()).toBe(false);
    expect(wrapper.findComponent({ name: 'SnapshotActionButton' }).exists()).toBe(false);
    expect(wrapper.text()).not.toContain('balance_view.chart_live');
    expect(wrapper.text()).not.toContain('snapshot error');
    expect(wrapper.findComponent({ name: 'TimeframeSelector' }).exists()).toBe(true);
  });

  it('should keep the exchange rate status available during loading without the live balance caption', () => {
    state.loading = true;
    wrapper = createWrapper();

    expect(wrapper.text()).toContain('overall_balances.loading');
    expect(wrapper.findComponent({ name: 'NetValueRateStatus' }).exists()).toBe(true);
    expect(wrapper.text()).not.toContain('balance_view.chart_live');
  });

  it('should show saved snapshots while the live point is incomplete', async () => {
    useBalanceRefreshState().reset();
    state.chart = { data: [100, 200, 0].map(value => bigNumberify(value)), snapshotCount: 2, times: [1, 2, 3] };
    wrapper = createWrapper();

    const chart = wrapper.getComponent({ name: 'NetWorthChart' });
    expect(chart.props('chartData').missingValues).toEqual([false, false, true]);
    expect(wrapper.find('[data-testid=net-value-updating]').exists()).toBe(true);
    useBalanceRefreshState().settleFirstLoad();
    await nextTick();
    expect(chart.props('chartData').missingValues).toBeUndefined();
    expect(wrapper.find('[data-testid=net-value-updating]').exists()).toBe(false);
  });

  it('should show a skeleton instead of a zero while the first balances load', () => {
    state.loading = true;
    state.netWorthLoading = true;
    wrapper = createWrapper();

    expect(wrapper.find(skeletonSelector).exists()).toBe(true);
    expect(wrapper.find(netWorthSelector).exists()).toBe(false);
    expect(wrapper.find(deltaSkeletonSelector).exists()).toBe(true);
  });

  it('should skeleton the header before any balance work is submitted', () => {
    state.loading = false;
    state.netWorthLoading = true;
    wrapper = createWrapper();

    expect(wrapper.find(skeletonSelector).exists()).toBe(true);
    expect(wrapper.find(deltaSkeletonSelector).exists()).toBe(true);
  });

  it('should keep showing a known net worth and a muted delta during a refresh', () => {
    state.loading = true;
    state.netWorthLoading = false;
    state.chart = { data: [bigNumberify('1000'), bigNumberify('1500.5')], snapshotCount: 1, times: [1, 2] };
    wrapper = createWrapper();

    expect(wrapper.find(skeletonSelector).exists()).toBe(false);
    expect(wrapper.find(netWorthSelector).text()).toBe('1500.5');
    expect(wrapper.find(deltaSkeletonSelector).exists()).toBe(false);

    const delta = wrapper.get(deltaSelector);
    expect(delta.attributes('aria-busy')).toBe('true');
    expect(delta.classes()).toContain('text-rui-text-secondary!');
    expect(delta.classes()).not.toContain('text-rui-success!');
  });

  it('should show a cached total muted while the first load runs', () => {
    setActivePinia(createPinia());
    state.netWorthLoading = false;
    state.chart = { data: [bigNumberify('1000'), bigNumberify('1500.5')], snapshotCount: 1, times: [1, 2] };
    wrapper = createWrapper();

    const total = wrapper.get(netWorthSelector);
    expect(total.text()).toBe('1500.5');
    expect(total.attributes('aria-busy')).toBe('true');
    expect(total.classes()).toContain('text-rui-text-secondary');
    expect(wrapper.get(deltaSelector).attributes('aria-busy')).toBe('true');
  });

  it('should show the net worth and the delta once everything settles', () => {
    state.chart = { data: [bigNumberify('1000'), bigNumberify('1500.5')], snapshotCount: 1, times: [1, 2] };
    wrapper = createWrapper();

    expect(wrapper.find(skeletonSelector).exists()).toBe(false);
    expect(wrapper.find(netWorthSelector).text()).toBe('1500.5');
    expect(wrapper.find(deltaSkeletonSelector).exists()).toBe(false);

    const delta = wrapper.get(deltaSelector);
    expect(delta.attributes('aria-busy')).toBe('false');
    expect(delta.classes()).toContain('text-rui-success!');
    expect(wrapper.get(netWorthSelector).attributes('aria-busy')).toBe('false');
  });

  it('should show no delta amount when there is no snapshot to compare with', async () => {
    state.chart = {
      data: [bigNumberify(0), bigNumberify('1500.5')],
      snapshotCount: 1,
      times: [1, 2],
    };
    wrapper = createWrapper();
    await nextTick();

    expect(wrapper.find('[data-testid=overall-balances-delta-amount]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain('0.00');
  });

  it('should show the delta amount against a real snapshot', async () => {
    state.chart = {
      data: [bigNumberify('1000'), bigNumberify('1500.5')],
      snapshotCount: 1,
      times: [1, 2],
    };
    wrapper = createWrapper();
    await nextTick();

    expect(wrapper.find('[data-testid=overall-balances-delta-amount]').text()).toBe('500.5');
  });

  it('should show an increase from a negative first balance after leading zeros', () => {
    state.chart = {
      data: [0, -100, 2000, 1500.5].map(amount => bigNumberify(amount)),
      snapshotCount: 3,
      times: [1, 2, 3, 4],
    };
    wrapper = createWrapper();

    expect(wrapper.get('[data-testid=overall-balances-delta-amount]').text()).toBe('1600.5');
    expect(wrapper.get(`${deltaSelector} [data-testid=percentage-display]`).text()).toBe('1,600.50');
  });

  it('should mark the delta approximate only when a point uses an estimated rate', async () => {
    wrapper = createWrapper();
    expect(wrapper.find('[data-testid=overall-balances-delta-approximate]').exists()).toBe(false);
    wrapper.unmount();

    state.chart = {
      data: [bigNumberify(1), bigNumberify(2)],
      estimated: [true, false],
      snapshotCount: 1,
      times: [1, 2],
    };
    wrapper = createWrapper();
    await nextTick();
    expect(wrapper.find('[data-testid=overall-balances-delta-approximate]').exists()).toBe(true);
  });

  describe('when the net value read failed', () => {
    const errorSelector = '[data-testid=net-value-error]';

    function failWith(message: string): VueWrapper<InstanceType<typeof OverallBalances>> {
      const created = createWrapper();
      set(storeToRefs(useStatisticsStore()).netValueError, message);
      return created;
    }

    it('should say why the graph is empty rather than leaving a blank chart', async () => {
      wrapper = failWith('backend is down');
      await nextTick();

      expect(wrapper.find(errorSelector).text()).toContain('backend is down');
    });

    it('should stay quiet while the load is still running', async () => {
      state.netWorthLoading = true;
      wrapper = failWith('backend is down');
      await nextTick();

      expect(wrapper.find(errorSelector).exists()).toBe(false);
    });

    it('should show nothing when the read succeeded', () => {
      wrapper = createWrapper();

      expect(wrapper.find(errorSelector).exists()).toBe(false);
    });

    it('should offer a retry that re-reads the net value', async () => {
      wrapper = failWith('backend is down');
      await nextTick();

      await wrapper.find('[data-testid=net-value-retry]').trigger('click');

      expect(mockFetchNetValue).toHaveBeenCalledOnce();
    });

    it('should show the retry as busy until the re-read settles', async () => {
      let settle: () => void = () => {};
      mockFetchNetValue.mockImplementationOnce(async () => new Promise<void>((resolve) => {
        settle = resolve;
      }));
      wrapper = failWith('backend is down');
      await nextTick();
      const retrySelector = '[data-testid=net-value-retry]';

      await wrapper.find(retrySelector).trigger('click');
      expect(wrapper.find(retrySelector).attributes('aria-busy')).toBe('true');

      settle();
      await flushPromises();
      expect(wrapper.find(retrySelector).attributes('aria-busy')).not.toBe('true');
    });
  });
});
