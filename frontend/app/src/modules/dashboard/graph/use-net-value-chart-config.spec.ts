import type { DataZoomComponentOption } from 'echarts/components';
import type { NetValueChartData } from '@/modules/dashboard/graph/types';
import { bigNumberify } from '@rotki/common';
import { get } from '@vueuse/core';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useNetValueChartConfig } from '@/modules/dashboard/graph/use-net-value-chart-config';

const state = vi.hoisted((): { graphZeroBased: boolean; showGraphRangeSelector: boolean; baseColor: string; isDark: boolean } => ({
  baseColor: '#123456',
  graphZeroBased: false,
  isDark: false,
  showGraphRangeSelector: false,
}));

vi.mock('@rotki/ui-library', async (importOriginal) => {
  const { computed } = await import('vue');
  return {
    ...await importOriginal<typeof import('@rotki/ui-library')>(),
    useRotkiTheme: (): Record<string, unknown> => ({ isDark: computed(() => state.isDark) }),
  };
});

vi.mock('@/modules/settings/use-setting', async (): Promise<{ useSetting: (key: string) => unknown }> => {
  const { computed } = await import('vue');
  return {
    useSetting: (key: string): unknown =>
      computed(() => (key === 'graphZeroBased' ? state.graphZeroBased : state.showGraphRangeSelector)),
  };
});

vi.mock('@/modules/statistics/use-graph', async (): Promise<{ useGraph: () => unknown }> => {
  const { computed } = await import('vue');
  return {
    useGraph: (): unknown => ({
      baseColor: computed(() => state.baseColor),
      gradient: computed(() => ({ color: state.baseColor })),
      secondaryColor: computed(() => '#3f3f46'),
    }),
  };
});

function chartData(overrides?: Partial<NetValueChartData>): NetValueChartData {
  return { data: [bigNumberify(10), bigNumberify(20)], snapshotCount: 2, times: [1, 2], ...overrides };
}

function seriesData(option: ReturnType<typeof useNetValueChartConfig>): unknown {
  const series = get(option.chartOption).series;
  const first = Array.isArray(series) ? series[0] : series;
  return first && 'data' in first ? first.data : undefined;
}

function markArea(option: ReturnType<typeof useNetValueChartConfig>): unknown {
  const series = get(option.chartOption).series;
  const first = Array.isArray(series) ? series[0] : series;
  return first && 'markArea' in first ? first.markArea : undefined;
}

function dataZoom(option: ReturnType<typeof useNetValueChartConfig>): DataZoomComponentOption[] {
  const zoom = get(option.chartOption).dataZoom;
  if (Array.isArray(zoom))
    return zoom;
  return zoom ? [zoom] : [];
}

describe('useNetValueChartConfig', () => {
  beforeEach(() => {
    state.graphZeroBased = false;
    state.showGraphRangeSelector = false;
    state.baseColor = '#123456';
    state.isDark = false;
  });

  it('should draw a lone snapshot while the live value is missing', () => {
    const option = useNetValueChartConfig(() => chartData({ missingValues: [false, true], snapshotCount: 1 }));
    const series = get(option.chartOption).series;
    expect(Array.isArray(series) ? series[0] : series).toMatchObject({ showSymbol: true });
    expect(seriesData(option)).toEqual([[1000, 10], [2000, Number.NaN]]);
  });

  it('should map times and values into millisecond data points', () => {
    const option = useNetValueChartConfig(() => chartData());
    expect(seriesData(option)).toEqual([[1000, 10], [2000, 20]]);
  });

  it('should break the line only for unpriced balances and draw real zeros through a restart', () => {
    const option = useNetValueChartConfig(() => chartData({
      data: [50, 0, 0, 20].map(value => bigNumberify(value)),
      historical: true,
      missingValues: [false, true, false, false],
      snapshotCount: 0,
      times: [1, 2, 3, 4],
    }));
    expect(get(option.chartOption)).toMatchObject({ series: [{ showSymbol: true }], useUTC: true });
    expect(seriesData(option)).toEqual([[1000, 50], [2000, Number.NaN], [3000, 0], [4000, 20]]);
  });

  it('should shade the stretches whose values are estimated, and nothing otherwise', () => {
    expect(markArea(useNetValueChartConfig(() => chartData()))).toBeUndefined();

    const option = useNetValueChartConfig(() => chartData({
      data: [bigNumberify(1), bigNumberify(2), bigNumberify(3)],
      estimated: [false, true, false],
      times: [10, 20, 30],
    }));
    expect(markArea(option)).toMatchObject({ data: [[{ xAxis: 15_000 }, { xAxis: 25_000 }]] });
  });

  it('should return an empty series when there is no data', () => {
    const option = useNetValueChartConfig(() => chartData({ data: [], times: [] }));
    expect(seriesData(option)).toEqual([]);
  });

  it('should include only the inside zoom when the range selector is hidden', () => {
    const option = useNetValueChartConfig(() => chartData());
    const zooms = dataZoom(option);
    expect(zooms).toHaveLength(1);
    expect(zooms[0].type).toBe('inside');
    expect(get(option.chartOption).grid).toMatchObject({ bottom: 16 });
  });

  it('should prepend the slider zoom when the range selector is shown', () => {
    state.showGraphRangeSelector = true;
    const option = useNetValueChartConfig(() => chartData());
    const zooms = dataZoom(option);
    expect(zooms).toHaveLength(2);
    expect(zooms[0].type).toBe('slider');
    expect(zooms[1].type).toBe('inside');
    expect(get(option.chartOption).grid).toMatchObject({ bottom: 48 });
  });

  it('should hide the slider handles when there is no range to span', () => {
    state.showGraphRangeSelector = true;
    const [empty] = dataZoom(useNetValueChartConfig(() => chartData({ data: [], times: [] })));
    expect(empty).toMatchObject({ show: false, type: 'slider' });

    const [single] = dataZoom(useNetValueChartConfig(() => chartData({ data: [bigNumberify(1)], times: [1] })));
    expect(single).toMatchObject({ show: false, type: 'slider' });

    const [filled] = dataZoom(useNetValueChartConfig(() => chartData()));
    expect(filled).toMatchObject({ show: true, type: 'slider' });
  });

  it('should tint the slider range with the graph color and keep its handles neutral', () => {
    state.showGraphRangeSelector = true;
    const [slider] = dataZoom(useNetValueChartConfig(() => chartData()));
    expect(slider).toMatchObject({
      fillerColor: '#1234561f',
      handleStyle: { borderColor: '#a1a1aa', color: '#ffffff' },
      moveHandleSize: 0,
    });
  });

  it('should fill the slider handles with a dark neutral in the dark theme', () => {
    state.showGraphRangeSelector = true;
    state.isDark = true;
    const [slider] = dataZoom(useNetValueChartConfig(() => chartData()));
    expect(slider).toMatchObject({ handleStyle: { borderColor: '#a1a1aa', color: '#27272a' } });
  });

  it('should persist the active zoom bounds from the range in seconds', () => {
    const option = useNetValueChartConfig(() => chartData(), () => ({ end: 20, start: 10 }));
    const zooms = dataZoom(option);
    expect(zooms[0].startValue).toBe(10000);
    expect(zooms[0].endValue).toBe(20000);
  });

  it('should omit zoom bounds when there is no active range', () => {
    const option = useNetValueChartConfig(() => chartData());
    const zooms = dataZoom(option);
    expect(zooms[0].startValue).toBeUndefined();
    expect(zooms[0].endValue).toBeUndefined();
  });

  it('should style the series with the graph colors', () => {
    state.baseColor = '#abcdef';
    const option = useNetValueChartConfig(() => chartData());
    const series = get(option.chartOption).series;
    const first = Array.isArray(series) ? series[0] : series;
    expect(first).toMatchObject({
      areaStyle: { color: '#abcdef' },
      itemStyle: { color: '#abcdef' },
      lineStyle: { color: '#abcdef' },
    });
  });

  describe('x axis labels', () => {
    function xAxisLabel(): unknown {
      const option = useNetValueChartConfig(() => chartData());
      const xAxis = get(option.chartOption).xAxis;
      const axis = Array.isArray(xAxis) ? xAxis[0] : xAxis;
      return axis?.axisLabel;
    }

    it('should drop labels that would draw over each other', () => {
      expect(xAxisLabel()).toMatchObject({ hideOverlap: true });
    });

    it('should name the month on a day tick', () => {
      expect(xAxisLabel()).toMatchObject({ formatter: { day: '{MMM} {d}', month: '{MMM}', year: '{yyyy}' } });
    });

    it('should leave the first and last data points unlabelled', () => {
      expect(xAxisLabel()).toMatchObject({ showMaxLabel: false, showMinLabel: false });
    });
  });

  describe('y axis min/max', () => {
    function yAxisMin(zeroBased: boolean): (value: { min: number; max: number }) => unknown {
      state.graphZeroBased = zeroBased;
      const option = useNetValueChartConfig(() => chartData());
      const yAxis = get(option.chartOption).yAxis;
      const axis = Array.isArray(yAxis) ? yAxis[0] : yAxis;
      const min = axis?.min;
      if (typeof min !== 'function')
        throw new TypeError('expected a function min');
      return min;
    }

    it('should clamp to zero when graphZeroBased is enabled', () => {
      expect(yAxisMin(true)({ max: 100, min: 40 })).toBe(0);
    });

    it('should include net debt on a zero-based graph', () => {
      expect(yAxisMin(true)({ max: 100, min: -40 })).toBe(-40);
    });

    it('should return zero when the minimum is already zero', () => {
      expect(yAxisMin(false)({ max: 100, min: 0 })).toBe(0);
    });

    it('should pad below the minimum when not zero based', () => {
      expect(yAxisMin(false)({ max: 100, min: 40 })).toBe(40 - (100 - 40) * 0.1);
    });
  });
});
