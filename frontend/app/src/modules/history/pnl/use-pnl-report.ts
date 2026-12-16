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
import { useI18n } from 'vue-i18n';
import { useRoute, useRouter } from 'vue-router';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { isSessionExpired } from '@/modules/core/api/response-handlers';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { type HistoricalBalanceProcessingProgress, useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useDataIssuesAutoReload } from '@/modules/history/data-issues/use-data-issues-auto-reload';
import { useDataIssuesSummary } from '@/modules/history/data-issues/use-data-issues-summary';
import {
  ALL_TIME_YEAR,
  CUSTOM_YEAR,
  type CustomRangeError,
  formatUtcRangeLabel,
  getCustomRangeError,
  isQuarterInFuture,
  mergePeriodQuery,
  parsePeriodQuery,
  type PnlPeriodState,
  resolvePeriodFilter,
} from '@/modules/history/pnl/pnl-period';
import { usePnlReportApi } from '@/modules/history/pnl/use-pnl-report-api';
import { type PnlReportSnapshot, usePnlSnapshotsStore } from '@/modules/history/pnl/use-pnl-snapshots-store';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { useSetting } from '@/modules/settings/use-setting';
import {
  ProcessingState,
  useHistoricalBalancesProcessing,
} from '@/modules/statistics/historical-balances/use-historical-balances-processing';

interface UsePnlReportReturn {
  customRangeError: ComputedRef<CustomRangeError | null>;
  error: DeepReadonly<Ref<string | undefined>>;
  hasProcessedSinceLoad: ComputedRef<boolean>;
  isInvalidCustomRange: ComputedRef<boolean>;
  isProcessing: ComputedRef<boolean>;
  isSnapshotUpdating: ComputedRef<boolean>;
  loadedFilter: ComputedRef<PnlSummaryFilter | undefined>;
  loading: DeepReadonly<Ref<boolean>>;
  modelCustomEnd: Ref<number | undefined>;
  modelCustomStart: Ref<number | undefined>;
  modelQuarter: Ref<Quarter>;
  modelYear: Ref<string>;
  processingFailure: DeepReadonly<Ref<string | undefined>>;
  /** How far the running pass got; absent while none runs or before it first reports. */
  processingProgress: ComputedRef<HistoricalBalanceProcessingProgress | undefined>;
  processingState: ComputedRef<ProcessingState>;
  processNow: () => Promise<void>;
  refresh: () => Promise<void>;
  reprocessCostBasis: () => Promise<void>;
  selectYear: (year: string) => void;
  summary: ComputedRef<PnlReportSummary | undefined>;
  utcRangeLabel: ComputedRef<string | null>;
}

function isSameFilter(a: PnlSummaryFilter | undefined, b: PnlSummaryFilter | undefined): boolean {
  return a?.fromTimestamp === b?.fromTimestamp && a?.toTimestamp === b?.toTimestamp;
}

/**
 * State and data loading for the History-based PnL Report page.
 *
 * @remarks
 * Selecting any year, quarter, all-time, or valid custom range persists the period in the route
 * query and triggers an immediate summary query (cancelling any in-flight request for an earlier
 * period). A period seen before shows its last report until the fresh one arrives. The report refreshes automatically when historical balances/cost basis processing,
 * sync, data-issue remediation, or the user's main currency changes.
 */
export function usePnlReport(initialYear: string = String(new Date().getUTCFullYear())): UsePnlReportReturn {
  const { locale } = useI18n({ useScope: 'global' });
  const route = useRoute();
  const router = useRouter();
  const initialPeriod = parsePeriodQuery(route.query, initialYear);

  const modelYear = shallowRef<string>(initialPeriod.year);
  const modelQuarter = shallowRef<Quarter>(initialPeriod.quarter);
  const modelCustomStart = shallowRef<number | undefined>(initialPeriod.customStart);
  const modelCustomEnd = shallowRef<number | undefined>(initialPeriod.customEnd);

  const loadedSnapshot = shallowRef<PnlReportSnapshot | undefined>();
  const loading = shallowRef<boolean>(false);
  const error = shallowRef<string | undefined>();

  const { fetchPnlSummary } = usePnlReportApi();
  const { findSnapshot, removeSnapshot, saveSnapshot } = usePnlSnapshotsStore();
  const { refreshSummary } = useDataIssuesSummary();
  const currencySymbol = useSetting('currencySymbol');
  const { historicalBalanceProcessingCompleted, processingPhase, processingProgress } = storeToRefs(useHistoricalBalanceProcessingStore());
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

  const hasProcessedSinceLoad = computed<boolean>(() => {
    const snapshot = get(loadedSnapshot);
    return !!snapshot && snapshot.completedPasses !== get(historicalBalanceProcessingCompleted);
  });

  const isSnapshotOutdated = computed<boolean>(() =>
    get(hasProcessedSinceLoad) || !isSameFilter(get(loadedSnapshot)?.filter, get(filter)));

  const isSnapshotUpdating = computed<boolean>(() => {
    if (!get(loadedSnapshot) || get(error) || get(isInvalidCustomRange))
      return false;
    return get(loading) || get(isSnapshotOutdated);
  });

  const utcRangeLabel = computed<string | null>(() => {
    const active = get(filter);
    return formatUtcRangeLabel(active.fromTimestamp, active.toTimestamp, get(locale));
  });

  function currentPeriodState(): PnlPeriodState {
    return {
      customEnd: get(modelCustomEnd),
      customStart: get(modelCustomStart),
      quarter: get(modelQuarter),
      year: get(modelYear),
    };
  }

  function seedCustomBoundsFromYear(prevYear: string | undefined): void {
    if (get(modelCustomStart) !== undefined || get(modelCustomEnd) !== undefined)
      return;
    if (!prevYear || prevYear === ALL_TIME_YEAR || prevYear === CUSTOM_YEAR)
      return;

    const { fromTimestamp, toTimestamp } = resolvePeriodFilter(prevYear, get(modelQuarter));
    set(modelCustomStart, fromTimestamp);
    set(modelCustomEnd, toTimestamp !== undefined ? Math.min(toTimestamp, Math.floor(Date.now() / 1000)) : undefined);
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
    () => {
      const { changed, query } = mergePeriodQuery(route.query, currentPeriodState());
      if (changed)
        startPromise(router.replace({ query }));
    },
  );

  watch(
    () => route.query,
    (query) => {
      if (!mergePeriodQuery(query, currentPeriodState()).changed)
        return;

      const next = parsePeriodQuery(query, initialYear);
      isSyncingFromRoute = true;
      try {
        set(modelCustomStart, next.customStart);
        set(modelCustomEnd, next.customEnd);
        set(modelQuarter, next.quarter);
        set(modelYear, next.year);
      }
      finally {
        isSyncingFromRoute = false;
      }
    },
    { deep: true },
  );

  /**
   * Puts the period's last report on screen while its fresh one loads. One from before the latest
   * processing pass, or in another currency, stays off: its numbers are known to be wrong.
   */
  function showKnownSnapshot(activeFilter: PnlSummaryFilter): void {
    const displayed = get(loadedSnapshot);
    if (displayed && isSameFilter(displayed.filter, activeFilter))
      return;

    const known = findSnapshot(activeFilter);
    if (known?.completedPasses === get(historicalBalanceProcessingCompleted) && known.summary.profitCurrency === get(currencySymbol))
      set(loadedSnapshot, known);
  }

  async function load(activeFilter: PnlSummaryFilter): Promise<void> {
    activeController?.abort();
    const controller = new AbortController();
    activeController = controller;

    set(loading, true);
    set(error, undefined);
    showKnownSnapshot(activeFilter);
    try {
      const completedPasses = get(historicalBalanceProcessingCompleted);
      const response = await fetchPnlSummary(activeFilter, controller.signal);
      if (controller.signal.aborted)
        return;
      const snapshot: PnlReportSnapshot = { completedPasses, filter: activeFilter, summary: response };
      saveSnapshot(snapshot);
      set(loadedSnapshot, snapshot);
    }
    catch (error_: unknown) {
      if (controller.signal.aborted || isSessionExpired(error_))
        return;
      if (isRequestCancellation(error_)) {
        if (get(isSnapshotOutdated))
          set(loadedSnapshot, undefined);
        return;
      }
      removeSnapshot(activeFilter);
      set(loadedSnapshot, undefined);
      set(error, getErrorMessage(error_));
    }
    finally {
      if (activeController === controller)
        set(loading, false);
    }
  }

  /** Opens a whole year, as a drill-down from the all-time chart does. */
  function selectYear(selectedYear: string): void {
    set(modelQuarter, Quarter.ALL);
    set(modelYear, selectedYear);
  }

  async function refresh(): Promise<void> {
    if (get(isInvalidCustomRange))
      return;
    await load(get(filter));
  }

  async function refreshWithSummary(): Promise<void> {
    await Promise.all([refresh(), refreshSummary()]);
  }

  watch(
    [(): number | undefined => get(filter).fromTimestamp, (): number | undefined => get(filter).toTimestamp],
    () => {
      if (get(isInvalidCustomRange))
        return;
      startPromise(load(get(filter)));
      onWatcherCleanup(() => {
        activeController?.abort();
      });
    },
    { immediate: true },
  );

  watch(currencySymbol, () => {
    startPromise(refresh());
  });

  useDataIssuesAutoReload(refreshWithSummary);

  return {
    customRangeError,
    error: readonly(error),
    hasProcessedSinceLoad,
    isInvalidCustomRange,
    isProcessing: computed<boolean>(() => get(processingState) === ProcessingState.RUNNING),
    isSnapshotUpdating,
    loadedFilter: computed<PnlSummaryFilter | undefined>(() => get(loadedSnapshot)?.filter),
    loading: readonly(loading),
    modelCustomEnd,
    modelCustomStart,
    modelQuarter,
    modelYear,
    processingFailure,
    processingProgress: computed<HistoricalBalanceProcessingProgress | undefined>(() => get(processingProgress)),
    processingState,
    processNow,
    refresh,
    reprocessCostBasis,
    selectYear,
    summary: computed<PnlReportSummary | undefined>(() => get(loadedSnapshot)?.summary),
    utcRangeLabel,
  };
}
