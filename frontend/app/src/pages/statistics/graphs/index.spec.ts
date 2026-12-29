import { TimeFramePeriod } from '@rotki/common';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h, ref } from 'vue';
import StatisticsGraphs from './index.vue';

const { fetchNetValue, refresh } = vi.hoisted(() => ({
  fetchNetValue: vi.fn<() => Promise<void>>(),
  refresh: vi.fn<() => Promise<void>>(),
}));

vi.mock('@/modules/premium/premium', () => ({
  PremiumStatistics: { name: 'PremiumStatistics', template: '<div>Overview</div>' },
}));

vi.mock('@/modules/premium/use-feature-access', () => ({
  PremiumFeature: { GRAPHS_VIEW: 'graphsView' },
  useFeatureAccess: (): Record<string, unknown> => ({ allowed: ref<boolean>(true) }),
}));

vi.mock('@/modules/statistics/use-statistics-data-fetching', () => ({
  useStatisticsDataFetching: (): Record<string, unknown> => ({ fetchNetValue }),
}));

vi.mock('@/modules/dashboard/graph/use-net-value-timeframe', () => ({
  useNetValueTimeframe: (): Record<string, unknown> => ({
    setTimeframe: vi.fn(),
    startingDate: ref<number>(86400),
    timeframe: ref<TimeFramePeriod>(TimeFramePeriod.ALL),
    visibleTimeframes: ref<TimeFramePeriod[]>([TimeFramePeriod.ALL]),
  }),
}));

function createWrapper(): VueWrapper {
  return mount(StatisticsGraphs, {
    global: {
      stubs: {
        HistoricalNetWorthChart: defineComponent({
          name: 'HistoricalNetWorthChart',
          props: { startingDate: Number },
          setup(_, { expose }) {
            expose({ refresh });
            return () => h('div', 'History');
          },
        }),
        TimeframeSelector: true,
      },
    },
  });
}

describe('statistics graphs', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('should keep the overview as default and refresh only the selected source', async () => {
    const wrapper = createWrapper();
    expect(wrapper.text()).toContain('Overview');
    await wrapper.get('[data-testid=graphs-history]').trigger('click');
    await flushPromises();
    expect(wrapper.getComponent({ name: 'HistoricalNetWorthChart' }).props('startingDate')).toBe(86400);
    await wrapper.get('[data-testid=refresh-graphs]').trigger('click');
    await flushPromises();
    expect(refresh).toHaveBeenCalledOnce();
    expect(fetchNetValue).not.toHaveBeenCalled();
    await wrapper.get('[data-testid=graphs-overview]').trigger('click');
    await wrapper.get('[data-testid=refresh-graphs]').trigger('click');
    expect(fetchNetValue).toHaveBeenCalledOnce();
    expect(refresh).toHaveBeenCalledOnce();
  });
});
