import type { NetValueChartData } from '@/modules/dashboard/graph/types';
import type { useHistoricalNetWorth } from '@/modules/statistics/net-worth/use-historical-net-worth';
import { bigNumberify, Zero } from '@rotki/common';
import { mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import HistoricalNetWorthChart from '@/modules/dashboard/graph/HistoricalNetWorthChart.vue';

const history = await vi.hoisted(async () => {
  const { ref, shallowRef } = await import('vue');
  return {
    chartData: shallowRef<NetValueChartData>({ data: [], historical: true, snapshotCount: 0, times: [] }),
    error: ref<string>(),
    incomplete: ref<boolean>(false),
    loading: ref<boolean>(false),
    missing: shallowRef<ReadonlyMap<string, readonly number[]>>(new Map()),
    refresh: vi.fn<ReturnType<typeof useHistoricalNetWorth>['refresh']>(),
  };
});

vi.mock('@/modules/statistics/net-worth/use-historical-net-worth', () => ({
  useHistoricalNetWorth: (): typeof history => history,
}));

function createWrapper(): VueWrapper {
  return mount(HistoricalNetWorthChart, {
    global: {
      stubs: {
        AssetSelect: true,
        MissingDailyPrices: true,
        NetWorthChart: true,
        RuiDialog: { template: '<div><slot /></div>' },
      },
    },
    props: { startingDate: 100 },
  });
}

describe('historicalNetWorthChart', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    set(history.chartData, { data: [], historical: true, snapshotCount: 0, times: [] });
    set(history.error, undefined);
    set(history.incomplete, false);
    set(history.loading, false);
    set(history.missing, new Map());
    history.refresh.mockReset();
  });

  it('should distinguish loading from an empty period', async () => {
    set(history.loading, true);
    const wrapper = createWrapper();
    expect(wrapper.text()).toContain('balance_view.loading');
    expect(wrapper.text()).not.toContain('net_worth_chart.history_empty');

    set(history.loading, false);
    await nextTick();
    expect(wrapper.text()).toContain('net_worth_chart.history_empty');
    expect(wrapper.findComponent({ name: 'NetWorthChart' }).exists()).toBe(false);
  });

  it('should show why the read failed and retry historical net worth', async () => {
    set(history.error, 'History service unavailable');
    const wrapper = createWrapper();
    expect(wrapper.get('[role=alert]').text()).toContain('History service unavailable');
    await wrapper.get('[data-testid=historical-net-worth-retry]').trigger('click');
    expect(history.refresh).toHaveBeenCalledOnce();
  });

  it('should show available history with its coverage and warn when processing is incomplete', () => {
    const data = [bigNumberify(10), Zero, bigNumberify(20)];
    set(history.chartData, { data, historical: true, snapshotCount: 0, times: [100, 200, 300] });
    set(history.incomplete, true);
    const wrapper = createWrapper();
    expect(wrapper.getComponent({ name: 'NetWorthChart' }).props('chartData')).toMatchObject({ data });
    expect(wrapper.text()).toContain('net_worth_chart.history_incomplete');
    expect(wrapper.text()).toContain('net_worth_chart.history_coverage');
    expect(wrapper.find('[data-testid=history-prices-review]').exists()).toBe(false);
  });

  it('should keep all selected days editable as the chart revalues after each save', async () => {
    const days = [86400, 172800];
    set(history.missing, new Map([['ETH', days]]));
    const wrapper = createWrapper();
    await wrapper.get('[data-testid=history-prices-review]').trigger('click');
    await wrapper.get('[data-testid=history-prices-manual]').trigger('click');
    const editor = wrapper.getComponent({ name: 'MissingDailyPrices' });

    set(history.missing, new Map());
    await nextTick();
    expect(wrapper.find('[data-testid=history-prices-review]').exists()).toBe(false);
    expect(wrapper.getComponent({ name: 'MissingDailyPrices' }).element).toBe(editor.element);

    set(history.missing, new Map([['ETH', [days[1]]]]));
    await nextTick();
    expect(wrapper.getComponent({ name: 'MissingDailyPrices' }).props('days')).toEqual(days);
  });

  it('should offer missing prices for an entirely unpriced period and still draw an actual zero', async () => {
    const missing = new Map([['ETH', [100]]]);
    set(history.missing, missing);
    set(history.chartData, { data: [Zero], historical: true, missingValues: [true], snapshotCount: 0, times: [100] });
    const wrapper = createWrapper();
    expect(wrapper.text()).toContain('net_worth_chart.history_unpriced');
    expect(wrapper.getComponent({ name: 'HistoricalPriceGaps' }).props('missing')).toEqual(missing);
    expect(wrapper.findComponent({ name: 'NetWorthChart' }).exists()).toBe(false);

    set(history.chartData, { data: [Zero, Zero], historical: true, missingValues: [true, false], snapshotCount: 0, times: [100, 200] });
    await nextTick();
    expect(wrapper.findComponent({ name: 'NetWorthChart' }).exists()).toBe(true);
  });
});
