import type { NetValueChartData } from '@/modules/dashboard/graph/types';
import type { HistoricalNetValue } from '@/modules/statistics/net-worth/historical-net-value';
import { watchImmediate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, type MaybeRefOrGetter, onScopeDispose, readonly, type Ref, shallowRef, toValue, watch } from 'vue';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import { millisecondsToSeconds } from '@/modules/core/common/data/date';
import { logger } from '@/modules/core/common/logging/logging';
import { liveSessionKey } from '@/modules/core/session/session-lifecycle';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useHistoryStore } from '@/modules/history/use-history-store';
import { useSetting } from '@/modules/settings/use-setting';
import { useSyncCompleted } from '@/modules/shell/sync-progress/use-sync-completed';
import { useStatisticsApi } from '@/modules/statistics/api/use-statistics-api';
import { createDailyValuation, type DailyNetWorth } from '@/modules/statistics/net-worth/daily-net-worth';
import { useDailyPriceCache } from '@/modules/statistics/net-worth/use-daily-price-cache';
import { dayStart } from '@/modules/statistics/pricing/backfill-plan';
import { usePriceSeriesStore } from '@/modules/statistics/pricing/use-price-series-store';

interface UseHistoricalNetWorthReturn {
  chartData: ComputedRef<NetValueChartData>;
  loading: Readonly<Ref<boolean>>;
  error: Readonly<Ref<string | undefined>>;
  incomplete: Readonly<Ref<boolean>>;
  missing: ComputedRef<DailyNetWorth['missing']>;
  refresh: () => Promise<void>;
}

const EMPTY: DailyNetWorth = {
  chartData: { data: [], historical: true, snapshotCount: 0, times: [] },
  missing: new Map(),
};

function isIncomplete(history: HistoricalNetValue): boolean {
  return history.processingRequired || history.stale || history.processingStops > 0;
}

/** Values the active chart range from processed history and locally cached prices. */
export function useHistoricalNetWorth(
  enabled: MaybeRefOrGetter<boolean>,
  startingDate: MaybeRefOrGetter<number>,
): UseHistoricalNetWorthReturn {
  const result = shallowRef<DailyNetWorth>(EMPTY);
  const loading = shallowRef<boolean>(false);
  const error = shallowRef<string>();
  const incomplete = shallowRef<boolean>(false);
  const store = usePriceSeriesStore();
  const { dailyPrices: prices, dailyRecheck, dailyRevision } = storeToRefs(store);
  const { ignoredAssets } = storeToRefs(useAssetsStore());
  const { eventsVersion } = storeToRefs(useHistoryStore());
  const { historicalBalanceProcessingCompleted } = storeToRefs(useHistoricalBalanceProcessingStore());
  const { queryHistoricalNetValue } = useStatisticsApi();
  const { syncCompleted } = useSyncCompleted();
  const { read } = useDailyPriceCache();
  const session = liveSessionKey();
  const currency = useSetting('currencySymbol');
  const chartData = computed<NetValueChartData>(() => get(result).chartData);
  const missing = computed<DailyNetWorth['missing']>(() => get(result).missing);

  let latest = 0;
  let valuation: ReturnType<typeof createDailyValuation> | undefined;

  function reportFailure(reason: unknown): void {
    logger.error(reason);
    set(error, reason instanceof Error ? reason.message : String(reason));
  }

  async function load(force: boolean): Promise<void> {
    const request = ++latest;
    const target = get(currency);
    const key = get(session);
    const revision = get(dailyRevision);
    const current = (): boolean => request === latest && target === get(currency) && key === get(session) && revision === get(dailyRevision);
    valuation = undefined;
    set(result, EMPTY);
    set(incomplete, false);
    set(error, undefined);
    set(loading, toValue(enabled) && key !== undefined);
    if (!get(loading))
      return;

    try {
      const now = millisecondsToSeconds(Date.now());
      const history = await queryHistoricalNetValue(dayStart(toValue(startingDate)), now);
      if (!current())
        return;

      set(incomplete, isIncomplete(history));
      if (force)
        store.clearDaily();
      const daily = createDailyValuation(history, target, dayStart(now));
      await read(daily.update(get(prices)).missing, {
        current,
        preview: () => set(result, { chartData: daily.update(get(prices)).chartData, missing: EMPTY.missing }),
      });
      if (!current())
        return;

      valuation = daily;
      set(result, daily.update(get(prices)));
    }
    catch (error_: unknown) {
      if (current())
        reportFailure(error_);
    }
    finally {
      if (current())
        set(loading, false);
    }
  }

  watchImmediate([
    (): boolean => toValue(enabled),
    (): number => toValue(startingDate),
    currency,
    session,
    ignoredAssets,
    dailyRevision,
    eventsVersion,
    syncCompleted,
    historicalBalanceProcessingCompleted,
  ], async () => load(false));

  watch(prices, (quotes) => {
    if (valuation)
      set(result, valuation.update(quotes));
  });

  watch(dailyRecheck, async (recheck) => {
    const daily = valuation;
    if (!daily) {
      if (get(loading))
        await load(false);
      return;
    }

    const revision = get(dailyRevision);
    const current = (): boolean => daily === valuation && recheck === get(dailyRecheck) && revision === get(dailyRevision);
    try {
      await read(daily.update(get(prices)).missing, { current });
    }
    catch (error_: unknown) {
      if (current())
        reportFailure(error_);
    }
  });

  onScopeDispose(() => {
    latest++;
    valuation = undefined;
  });

  return {
    chartData,
    error: readonly(error),
    incomplete: readonly(incomplete),
    loading: readonly(loading),
    missing,
    refresh: async () => load(true),
  };
}
