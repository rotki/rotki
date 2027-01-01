import type { NetValueChartData } from '@/modules/dashboard/graph/types';
import { assert, type BigNumber, TimeFramePeriod, TimeFramePersist, timeframes, type TimeFrameSetting, TimeUnit } from '@rotki/common';
import { get, set } from '@vueuse/shared';
import dayjs from 'dayjs';
import { computed, type ComputedRef, onMounted, type Ref, ref, watch } from 'vue';
import { computeNetValueDelta, netValueChangePercent, type NetValueZoomRange } from '@/modules/dashboard/graph/net-value-stats';
import { usePremium } from '@/modules/premium/use-premium';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { isPeriodAllowed } from '@/modules/settings/settings-utils';
import { type SettingValue, useSetting } from '@/modules/settings/use-setting';
import { useSettingsOperations } from '@/modules/settings/use-settings-operations';
import { useStatisticsStore } from '@/modules/statistics/use-statistics-store';

interface UseNetValueTimeframeOptions {
  /** The appended live point is incomplete while balances refresh. */
  readonly livePending?: ComputedRef<boolean>;
  /** Runs after a new timeframe is put in the session and before it is persisted, e.g. to reset the chart zoom. */
  readonly onTimeframeChange?: () => void;
}

interface UseNetValueTimeframeReturn {
  readonly balanceDelta: ComputedRef<BigNumber>;
  readonly modelZoomRange: Ref<NetValueZoomRange | undefined>;
  readonly percentage: ComputedRef<string>;
  readonly timeframe: Readonly<Ref<SettingValue<'timeframe'>>>;
  readonly visibleTimeframes: Readonly<Ref<SettingValue<'visibleTimeframes'>>>;
  /** Historical balances are grouped by UTC day, while snapshots use the local day. */
  readonly startingDate: ComputedRef<number>;
  readonly timeframeData: ComputedRef<NetValueChartData>;
  readonly setTimeframe: (value: TimeFrameSetting) => Promise<void>;
}

/**
 * The net value graph's selected timeframe: the session setting, the chart data it selects, the
 * handler that switches it, and the guard that drops a premium-only period for non-premium users.
 */
export function useNetValueTimeframe(options: UseNetValueTimeframeOptions): UseNetValueTimeframeReturn {
  const { livePending, onTimeframeChange } = options;
  const modelZoomRange = ref<NetValueZoomRange>();

  const settingsRepo = useSettingsRepo();
  const statistics = useStatisticsStore();
  const timeframe = useSetting('timeframe');
  const visibleTimeframes = useSetting('visibleTimeframes');
  const premium = usePremium();
  const { updateFrontendSetting } = useSettingsOperations();

  const snapshots = timeframes((unit, amount) => dayjs().subtract(amount, unit).startOf(TimeUnit.DAY).unix());
  const history = timeframes((unit, amount) => dayjs.utc().subtract(amount, unit).startOf(TimeUnit.DAY).unix());
  const startingDate = computed<number>(() => history[get(timeframe)].startingDate());
  const timeframeData = computed<NetValueChartData>(() => {
    const series = statistics.getNetValue(snapshots[get(timeframe)].startingDate());
    if (!get(livePending) || series.snapshotCount === 0)
      return series;

    return { ...series, missingValues: series.times.map((_, index) => index >= series.snapshotCount) };
  });

  const stats = computed(() => {
    const { data, times } = get(timeframeData);
    return computeNetValueDelta(data, times, statistics.totalNetWorth, get(modelZoomRange));
  });

  const balanceDelta = computed<BigNumber>(() => get(stats).balanceDelta);
  const percentage = computed<string>(() => netValueChangePercent(get(stats)));

  async function setTimeframe(value: TimeFrameSetting): Promise<void> {
    assert(value !== TimeFramePersist.REMEMBER);
    settingsRepo.updateSession({ timeframe: value });
    onTimeframeChange?.();
    await updateFrontendSetting({ lastKnownTimeframe: value });
  }

  /**
   * Drops the zoom when the timeframe changes, so the header goes back to full-range numbers after
   * the user switches buttons. Watching the timeframe rather than the data leaves an active zoom
   * alone across routine balance refreshes.
   */
  function clearZoomForNewTimeframe(): void {
    set(modelZoomRange, undefined);
  }

  watch(timeframe, clearZoomForNewTimeframe);

  onMounted(() => {
    if (!get(premium) && !isPeriodAllowed(get(timeframe)))
      settingsRepo.updateSession({ timeframe: TimeFramePeriod.TWO_WEEKS });
  });

  return {
    balanceDelta,
    modelZoomRange,
    percentage,
    setTimeframe,
    startingDate,
    timeframe,
    timeframeData,
    visibleTimeframes,
  };
}
