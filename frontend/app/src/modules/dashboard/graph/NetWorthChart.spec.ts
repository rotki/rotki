import type { NetValueChartData } from '@/modules/dashboard/graph/types';
import type { useNetValueEventHandlers } from '@/modules/dashboard/graph/use-net-value-event-handlers';
import { bigNumberify } from '@rotki/common';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import NetWorthChart from '@/modules/dashboard/graph/NetWorthChart.vue';

vi.mock('vue-echarts', () => ({
  default: { name: 'VChart', props: ['option'], template: '<div />' },
}));

vi.mock('@/modules/dashboard/graph/use-net-value-event-handlers', async () => {
  const { ref } = await import('vue');
  const { bigNumberify } = await import('@rotki/common');
  return {
    useNetValueEventHandlers: (): ReturnType<typeof useNetValueEventHandlers> => ({
      setupChartEventHandlers: vi.fn(),
      setupZoomToolHandler: vi.fn(),
      tooltipData: ref({ currentBalance: false, timestamp: 86_400_000, value: bigNumberify(10), visible: true, x: 0, y: 0 }),
    }),
  };
});

function createWrapper(historical: boolean): VueWrapper {
  const chartData: NetValueChartData = {
    data: [bigNumberify(10)],
    estimated: [true],
    historical,
    snapshotCount: historical ? 0 : 1,
    times: [86_400],
  };

  return mount(NetWorthChart, {
    global: { stubs: { DateDisplay: true, FiatDisplay: true, NetValueRateStatus: true } },
    props: { chartData },
  });
}

describe('netWorthChart', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should label a partially priced day with its UTC date and omit snapshot exchange rates', () => {
    const wrapper = createWrapper(true);
    expect(wrapper.getComponent({ name: 'DateDisplay' }).props()).toMatchObject({ calendarDate: '1970-01-02', noTime: true });
    expect(wrapper.get('[data-testid=net-worth-chart-tooltip-estimated]').text()).toBe('net_worth_chart.partial_value');
    expect(wrapper.findComponent({ name: 'NetValueRateStatus' }).exists()).toBe(false);
  });

  it('should retain the exchange rate explanation and status for a snapshot', () => {
    const wrapper = createWrapper(false);
    expect(wrapper.get('[data-testid=net-worth-chart-tooltip-estimated]').text()).toBe('net_worth_chart.estimated_today');
    expect(wrapper.findComponent({ name: 'NetValueRateStatus' }).exists()).toBe(true);
  });
});
