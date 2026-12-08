import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import {
  computed,
  type ComputedRef,
  type DeepReadonly,
  onWatcherCleanup,
  readonly,
  type Ref,
  shallowRef,
  watch,
} from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { isSessionExpired } from '@/modules/core/api/response-handlers';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useDataIssuesAutoReload } from '@/modules/history/data-issues/use-data-issues-auto-reload';
import {
  ALL_TIME_YEAR,
  CUSTOM_YEAR,
  type CustomRangeError,
  formatUtcRangeLabel,
  getCustomRangeError,
  isQuarterInFuture,
  mergePeriodQuery,
  parsePeriodQuery,
  resolvePeriodFilter,
} from '@/modules/history/pnl/pnl-period';
import { usePnlReportApi } from '@/modules/history/pnl/use-pnl-report-api';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { useSetting } from '@/modules/settings/use-setting';
import {
  ProcessingState,
  useHistoricalBalancesProcessing,
} from '@/modules/statistics/historical-balances/use-historical-balances-processing';

interface UsePnlReportReturn {
  customRangeError: ComputedRef<CustomRangeError | null>;
  error: DeepReadonly<Ref<string | undefined>>;
  filter: ComputedRef<PnlSummaryFilter>;
  isInvalidCustomRange: ComputedRef<boolean>;
  loadedFilter: ComputedRef<PnlSummaryFilter | undefined>;
  loading: DeepReadonly<Ref<boolean>>;
  modelCustomEnd: Ref<number | undefined>;
  modelCustomStart: Ref<number | undefined>;
  modelQuarter: Ref<Quarter>;
  modelYear: Ref<string>;
  processingFailure: DeepReadonly<Ref<string | undefined>>;
  processingState: ComputedRef<ProcessingState>;
  processNow: () => Promise<void>;
  refresh: () => Promise<void>;
  reprocessCostBasis: () => Promise<void>;
  summary: ComputedRef<PnlReportSummary | undefined>;
  utcRangeLabel: ComputedRef<string | null>;
}

/**
 * State and data loading for the History-based PnL Report page.
 *
 * @remarks
 * Selecting any year, quarter, all-time, or valid custom range persists the period in the route
 * query and triggers an immediate summary query (cancelling any in-flight request for an earlier
 * period). The report refreshes automatically when historical balances/cost basis processing,
 * sync, data-issue remediation, or the user's main currency changes.
 */
export function usePnlReport(initialYear: string = String(new Date().getUTCFullYear())): UsePnlReportReturn {
  const route = useRoute();
  const router = useRouter();
  const initialPeriod = parsePeriodQuery(route.query, initialYear);

  const modelYear = shallowRef<string>(initialPeriod.year);
  const modelQuarter = shallowRef<Quarter>(initialPeriod.quarter);
  const modelCustomStart = shallowRef<number | undefined>(initialPeriod.customStart);
  const modelCustomEnd = shallowRef<number | undefined>(initialPeriod.customEnd);

  const summary = shallowRef<PnlReportSummary | undefined>();
  const loadedFilter = shallowRef<PnlSummaryFilter | undefined>();
  const loading = shallowRef<boolean>(false);
  const error = shallowRef<string | undefined>();

  const { fetchPnlSummary } = usePnlReportApi();
  const currencySymbol = useSetting('currencySymbol');
  const { processingPhase } = storeToRefs(useHistoricalBalanceProcessingStore());
  const {
    failure: processingFailure,
    processNow,
    reprocessCostBasis,
    state: rawProcessingState,
  } = useHistoricalBalancesProcessing();

  let activeController: AbortController | undefined;
  let isSyncingFromRoute = false;

  const processingState = computed<ProcessingState>(() =>
    (get(processingPhase) !== undefined ? ProcessingState.RUNNING : get(rawProcessingState)));

  const customRangeError = computed<CustomRangeError | null>(() =>
    getCustomRangeError(get(modelYear), get(modelCustomStart), get(modelCustomEnd)));

  const isInvalidCustomRange = computed<boolean>(() => get(customRangeError) !== null);

  const filter = computed<PnlSummaryFilter>(() =>
    resolvePeriodFilter(get(modelYear), get(modelQuarter), get(modelCustomStart), get(modelCustomEnd)));

  const utcRangeLabel = computed<string | null>(() => {
    const active = get(filter);
    return formatUtcRangeLabel(active.fromTimestamp, active.toTimestamp);
  });

  function seedCustomBoundsFromYear(prevYear: string | undefined): void {
    if (get(modelCustomStart) !== undefined || get(modelCustomEnd) !== undefined)
      return;
    if (!prevYear || prevYear === ALL_TIME_YEAR || prevYear === CUSTOM_YEAR)
      return;

    const previousBounds = resolvePeriodFilter(prevYear, get(modelQuarter));
    const nowSeconds = Math.floor(Date.now() / 1000);
    set(modelCustomStart, previousBounds.fromTimestamp);
    set(
      modelCustomEnd,
      previousBounds.toTimestamp !== undefined
        ? Math.min(previousBounds.toTimestamp, nowSeconds)
        : undefined,
    );
  }

  /**
   * Switching from an older year to the current year resets an unreachable future quarter to All;
   * switching into Custom seeds its pickers from the previously active bounds when unset, and
   * leaving Custom clears stale custom bounds so re-entering Custom seeds from the new year.
   */
  watch(
    modelYear,
    (nextYear, prevYear) => {
      if (isSyncingFromRoute)
        return;

      if (nextYear === CUSTOM_YEAR) {
        seedCustomBoundsFromYear(prevYear);
        return;
      }

      if (prevYear === CUSTOM_YEAR) {
        set(modelCustomStart, undefined);
        set(modelCustomEnd, undefined);
      }

      if (nextYear === ALL_TIME_YEAR || isQuarterInFuture(nextYear, get(modelQuarter)))
        set(modelQuarter, Quarter.ALL);
    },
    { flush: 'sync' },
  );

  watch(
    [modelYear, modelQuarter, modelCustomStart, modelCustomEnd],
    ([year, quarter, customStart, customEnd]) => {
      const { changed, query } = mergePeriodQuery(route.query, {
        customEnd,
        customStart,
        quarter,
        year,
      });
      if (!changed)
        return;
      startPromise(router.replace({ query }));
    },
  );

  watch(
    () => route.query,
    (query) => {
      const { changed } = mergePeriodQuery(query, {
        customEnd: get(modelCustomEnd),
        customStart: get(modelCustomStart),
        quarter: get(modelQuarter),
        year: get(modelYear),
      });
      if (!changed)
        return;

      const next = parsePeriodQuery(query, initialYear);
      isSyncingFromRoute = true;
      try {
        if (next.customStart !== get(modelCustomStart))
          set(modelCustomStart, next.customStart);
        if (next.customEnd !== get(modelCustomEnd))
          set(modelCustomEnd, next.customEnd);
        if (next.quarter !== get(modelQuarter))
          set(modelQuarter, next.quarter);
        if (next.year !== get(modelYear))
          set(modelYear, next.year);
      }
      finally {
        isSyncingFromRoute = false;
      }
    },
    { deep: true },
  );

  async function load(activeFilter: PnlSummaryFilter): Promise<void> {
    activeController?.abort();
    const controller = new AbortController();
    activeController = controller;

    set(loading, true);
    set(error, undefined);
    try {
      const response = await fetchPnlSummary(activeFilter, controller.signal);
      if (controller.signal.aborted)
        return;
      set(summary, response);
      set(loadedFilter, activeFilter);
    }
    catch (error_: unknown) {
      if (controller.signal.aborted || isRequestCancellation(error_) || isSessionExpired(error_))
        return;
      set(error, getErrorMessage(error_));
    }
    finally {
      if (activeController === controller)
        set(loading, false);
    }
  }

  async function refresh(): Promise<void> {
    if (get(isInvalidCustomRange))
      return;
    await load(get(filter));
  }

  watch(
    [(): number | undefined => get(filter).fromTimestamp, (): number | undefined => get(filter).toTimestamp],
    ([fromTimestamp, toTimestamp]) => {
      if (get(isInvalidCustomRange))
        return;
      startPromise(load({
        ...(fromTimestamp !== undefined ? { fromTimestamp } : {}),
        ...(toTimestamp !== undefined ? { toTimestamp } : {}),
      }));
      onWatcherCleanup(() => {
        activeController?.abort();
      });
    },
    { immediate: true },
  );

  watch(currencySymbol, () => {
    startPromise(refresh());
  });

  useDataIssuesAutoReload(refresh);

  return {
    customRangeError,
    error: readonly(error),
    filter,
    isInvalidCustomRange,
    loadedFilter: computed<PnlSummaryFilter | undefined>(() => get(loadedFilter)),
    loading: readonly(loading),
    modelCustomEnd,
    modelCustomStart,
    modelQuarter,
    modelYear,
    processingFailure,
    processingState,
    processNow,
    refresh,
    reprocessCostBasis,
    summary: computed<PnlReportSummary | undefined>(() => get(summary)),
    utcRangeLabel,
  };
}
