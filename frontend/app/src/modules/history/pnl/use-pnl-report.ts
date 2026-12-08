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
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { isSessionExpired } from '@/modules/core/api/response-handlers';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import {
  ALL_TIME_YEAR,
  CUSTOM_YEAR,
  formatUtcRangeLabel,
  isQuarterInFuture,
  resolvePeriodFilter,
} from '@/modules/history/pnl/pnl-period';
import { usePnlReportApi } from '@/modules/history/pnl/use-pnl-report-api';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import {
  type ProcessingState,
  useHistoricalBalancesProcessing,
} from '@/modules/statistics/historical-balances/use-historical-balances-processing';

interface UsePnlReportReturn {
  error: DeepReadonly<Ref<string | undefined>>;
  filter: ComputedRef<PnlSummaryFilter>;
  isInvalidCustomRange: ComputedRef<boolean>;
  loading: DeepReadonly<Ref<boolean>>;
  modelCustomEnd: Ref<number | undefined>;
  modelCustomStart: Ref<number | undefined>;
  modelQuarter: Ref<Quarter>;
  modelYear: Ref<string>;
  processingFailure: DeepReadonly<Ref<string | undefined>>;
  processingState: DeepReadonly<Ref<ProcessingState>>;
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
 * Selecting any year, quarter, all-time, or valid custom range triggers an immediate summary query
 * (cancelling any in-flight request for an earlier period). When a background historical-balances
 * and cost-basis pass completes, the report automatically refreshes for the active period.
 */
export function usePnlReport(initialYear: string = String(new Date().getUTCFullYear())): UsePnlReportReturn {
  const modelYear = shallowRef<string>(initialYear);
  const modelQuarter = shallowRef<Quarter>(Quarter.ALL);
  const modelCustomStart = shallowRef<number | undefined>();
  const modelCustomEnd = shallowRef<number | undefined>();

  const summary = shallowRef<PnlReportSummary | undefined>();
  const loading = shallowRef<boolean>(false);
  const error = shallowRef<string | undefined>();

  const { fetchPnlSummary } = usePnlReportApi();
  const { historicalBalanceProcessingCompleted } = storeToRefs(useHistoricalBalanceProcessingStore());
  const {
    failure: processingFailure,
    processNow,
    reprocessCostBasis,
    state: processingState,
  } = useHistoricalBalancesProcessing();

  let activeController: AbortController | undefined;

  const isInvalidCustomRange = computed<boolean>(() => {
    if (get(modelYear) !== CUSTOM_YEAR)
      return false;
    const start = get(modelCustomStart);
    const end = get(modelCustomEnd);
    return start !== undefined && end !== undefined && start > end;
  });

  const filter = computed<PnlSummaryFilter>(() =>
    resolvePeriodFilter(get(modelYear), get(modelQuarter), get(modelCustomStart), get(modelCustomEnd)));

  const utcRangeLabel = computed<string | null>(() => {
    const active = get(filter);
    return formatUtcRangeLabel(active.fromTimestamp, active.toTimestamp);
  });

  /**
   * Switching from an older year to the current year resets an unreachable future quarter to All;
   * switching into Custom seeds its pickers from the previously active bounds when unset.
   */
  watch(modelYear, (nextYear, prevYear) => {
    if (nextYear === CUSTOM_YEAR) {
      if (get(modelCustomStart) === undefined && get(modelCustomEnd) === undefined && prevYear && prevYear !== ALL_TIME_YEAR && prevYear !== CUSTOM_YEAR) {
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
      return;
    }

    if (nextYear === ALL_TIME_YEAR) {
      set(modelQuarter, Quarter.ALL);
      return;
    }

    if (isQuarterInFuture(nextYear, get(modelQuarter)))
      set(modelQuarter, Quarter.ALL);
  });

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

  watch(historicalBalanceProcessingCompleted, () => {
    startPromise(refresh());
  });

  return {
    error: readonly(error),
    filter,
    isInvalidCustomRange,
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
