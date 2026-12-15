import type { TablePaginationData } from '@rotki/ui-library';
import type { Collection } from '@/modules/core/common/collection';
import type { FieldDef } from '@/modules/core/table/pill/core/types';
import type { Filters } from '@/modules/history/data-issues/data-issue-filter-keys';
import type { DataIssue, DataIssuesRequestPayload } from '@/modules/history/data-issues/schemas';
import { startPromise } from '@shared/utils';
import { useIntervalFn, useTimeoutFn } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, readonly, type Ref, ref, shallowRef, toValue, watch, type WritableComputedRef } from 'vue';
import { useRouter } from 'vue-router';
import { useServerTable } from '@/modules/core/table/use-server-table';
import { DEFAULT_LIST_STATES, IssueState, NON_TERMINAL_STATES } from '@/modules/history/data-issues/constants';
import { isManualOnlyFilter } from '@/modules/history/data-issues/data-issues-panel-utils';
import { useDataIssueFields } from '@/modules/history/data-issues/use-data-issue-fields';
import { useDataIssueSurfaceActions, type UseDataIssueSurfaceActionsReturn } from '@/modules/history/data-issues/use-data-issue-surface-actions';
import { useDataIssues } from '@/modules/history/data-issues/use-data-issues';
import { useDataIssuesAutoReload, useDataIssuesReload } from '@/modules/history/data-issues/use-data-issues-auto-reload';
import { type DetectionResult, useDataIssuesDetection } from '@/modules/history/data-issues/use-data-issues-detection';
import { type DataIssuesProcessingSnapshot, useDataIssuesHealth } from '@/modules/history/data-issues/use-data-issues-health';
import { type DataIssuesPnlScope, useDataIssuesPnlScope } from '@/modules/history/data-issues/use-data-issues-pnl-scope';
import { useDataIssuesSummary } from '@/modules/history/data-issues/use-data-issues-summary';

interface UseDataIssuesPageListReturn extends Omit<UseDataIssueSurfaceActionsReturn, 'detailBusy' | 'detailFailure'> {
  /** The page of issues the table shows. */
  collection: Ref<Collection<DataIssue>>;
  confirmedActive: ComputedRef<boolean>;
  confirmedCount: Ref<number>;
  counts: ReturnType<typeof useDataIssuesSummary>['counts'];
  detect: () => Promise<DetectionResult>;
  detectFailure: ReturnType<typeof useDataIssuesDetection>['detectFailure'];
  detecting: Readonly<Ref<boolean>>;
  /** Whether a detail or remediation action is in flight for the open drawer. */
  drawerBusy: ComputedRef<boolean>;
  /** Failure scoped to the currently selected issue in the drawer. */
  drawerFailure: UseDataIssueSurfaceActionsReturn['detailFailure'];
  /** The last accounting health check failed, so a 0 cannot affirm health. */
  healthError: ReturnType<typeof useDataIssuesHealth>['healthError'];
  healthFailed: ReturnType<typeof useDataIssuesHealth>['healthFailed'];
  /** The last summary refresh failed, so `counts` are stale and a 0 does not mean all clear. */
  summaryFailed: Ref<boolean>;
  dismissInlinePanels: () => void;
  fetchIssue: (id: number) => Promise<{ issue?: DataIssue; error?: string }>;
  fields: FieldDef[];
  /** The table's pill filters, bound two-way to the filter bar. */
  modelFilters: WritableComputedRef<Filters>;
  /** The table's paging, bound two-way to the table. */
  modelPagination: WritableComputedRef<TablePaginationData>;
  /** Whether the loading indicator shows, held up for a minimum time. */
  showLoading: Readonly<Ref<boolean>>;
  /** All clear only when table, summary, and health reads succeeded and history processing is current. */
  isAllClear: ComputedRef<boolean>;
  isChecking: ComputedRef<boolean>;
  /** Whether the summary bar may affirm all clear (loaded, no failures, processing current). */
  isSummaryReady: ComputedRef<boolean>;
  /** Whether history processing is outstanding, running, or failed. */
  isWaitingForProcessing: ComputedRef<boolean>;
  /** Snapshot driving the waiting screen and inline refresh banner. */
  processingStatus: ComputedRef<DataIssuesProcessingSnapshot>;
  /** True when the full-page waiting screen should replace the table (no existing issues yet). */
  showWaitingForProcessing: ComputedRef<boolean>;
  activeStates: ComputedRef<string[]>;
  hasActiveFilters: ComputedRef<boolean>;
  isEmpty: ComputedRef<boolean>;
  /** Removes the Realized PnL report scope from the URL and table query. */
  clearPnlScope: () => void;
  /** Active Realized PnL report scope, when navigated from a Realized PnL review link. */
  pnlScope: Readonly<Ref<DataIssuesPnlScope | undefined>>;
  /** Formatted UTC range label for the active Realized PnL scope, or `null` for all-time. */
  pnlScopeRangeLabel: ComputedRef<string | null>;
  processNow: () => Promise<void>;
  /** Reloads the table, summary, and accounting health together. */
  reloadAll: () => Promise<void>;
  selectConfirmed: () => void;
  selectState: (issueState: IssueState) => void;
  clearFilters: () => void;
}

/**
 * The data issues page's server table and the summary above it, kept fresh by a poll while rows
 * auto-remediate and by the completions that change the issues.
 *
 * @param mainPage - whether the list is shown as its own page, which keeps its state in the URL
 */
export function useDataIssuesPageList(mainPage: MaybeRefOrGetter<boolean>): UseDataIssuesPageListReturn {
  const router = useRouter();
  const { fetchData, fetchIssue } = useDataIssues();
  const { baselineTotal, confirmedCount, counts, dismissInlinePanels, refreshSummary, summaryFailed } = useDataIssuesSummary();
  const {
    healthError,
    healthFailed,
    isHealthCurrent,
    isWaitingForProcessing,
    processingStatus,
    processNow,
    refreshHealth,
  } = useDataIssuesHealth();
  const fields = useDataIssueFields();
  const tableFilters = ref<Filters>({});
  const { pnlScope, pnlScopeParamSource, pnlScopeRangeLabel, resetPnlScope } = useDataIssuesPnlScope(() => toValue(mainPage));

  const {
    collection: state,
    error: fetchError,
    filter: modelFilters,
    isLoading,
    markUserIntent,
    pagination: modelPagination,
    refetch: refresh,
    setFilter: updateFilter,
  } = useServerTable<DataIssue, DataIssuesRequestPayload, Filters>({
    fetch: fetchData,
    fields,
    filters: tableFilters,
    params: [
      {
        isDefault: true,
        to: 'request',
        values: computed<Record<string, unknown>>(() => {
          if (isManualOnlyFilter(get(tableFilters).manualOnly))
            return {};
          return { state: [...(get(pnlScope) ? NON_TERMINAL_STATES : DEFAULT_LIST_STATES)] };
        }),
      },
      pnlScopeParamSource,
    ],
    urlState: toValue(mainPage) ? { keep: ['issue'], mode: 'route' } : { mode: 'none' },
  });

  const activeStates = computed<string[]>(() => {
    const value = get(modelFilters).state;
    if (Array.isArray(value))
      return value.map(item => item.toString());
    return value ? [value.toString()] : [];
  });

  const confirmedActive = computed<boolean>(() => isManualOnlyFilter(get(modelFilters).manualOnly));
  const hasActiveFilters = computed<boolean>(() => Object.keys(get(modelFilters)).length > 0 || Boolean(get(pnlScope)));
  const isEmpty = computed<boolean>(() => get(state).data.length === 0);
  const hasRemediatingRows = computed<boolean>(() =>
    get(state).data.some(issue => issue.state === IssueState.AUTO_REMEDIATING),
  );

  function clearPnlScope(): void {
    if (!get(pnlScope))
      return;
    markUserIntent();
    resetPnlScope();
  }

  function selectState(issueState: IssueState): void {
    const next = { ...get(modelFilters) };
    delete next.manualOnly;
    if (get(pnlScope) && !NON_TERMINAL_STATES.includes(issueState))
      resetPnlScope();
    updateFilter({ ...next, state: [issueState] }, 'user');
  }

  function selectConfirmed(): void {
    const next = { ...get(modelFilters) };
    delete next.state;
    if (get(pnlScope))
      resetPnlScope();
    updateFilter({ ...next, manualOnly: true }, 'user');
  }

  function clearFilters(): void {
    if (get(pnlScope))
      resetPnlScope();
    updateFilter({}, 'user');
  }

  const { loadedOnce, reloadAll } = useDataIssuesReload(refresh, refreshSummary, refreshHealth);

  const hasAnyIssues = computed<boolean>(() => !get(isEmpty) || get(baselineTotal) > 0);

  const isChecking = computed<boolean>(() =>
    !get(loadedOnce) && !get(hasAnyIssues) && !get(fetchError) && !get(summaryFailed) && !get(healthFailed),
  );

  /** True once loaded with no read failures and completed, current history processing. */
  const isSummaryReady = computed<boolean>(() =>
    get(loadedOnce) && !get(fetchError) && !get(summaryFailed) && get(isHealthCurrent),
  );

  /** All clear only when table, summary, and health reads succeeded and history processing is current. */
  const isAllClear = computed<boolean>(() => get(isSummaryReady) && !get(hasAnyIssues));

  /** Full-page waiting screen only when no existing issues are present to keep visible. */
  const showWaitingForProcessing = computed<boolean>(() =>
    get(loadedOnce) && !get(hasAnyIssues) && !get(summaryFailed) && !get(fetchError) && get(isWaitingForProcessing),
  );

  // Holding the indicator this long keeps a fast fetch, or the remediation poll, from flickering it.
  const MIN_LOADING_MS = 500;
  const showLoading = shallowRef<boolean>(false);
  const canHide = shallowRef<boolean>(true);
  const { start: startMinLoading } = useTimeoutFn(() => {
    set(canHide, true);
    if (!get(isLoading))
      set(showLoading, false);
  }, MIN_LOADING_MS, { immediate: false });

  /**
   * Holds the spinner up for at least {@link MIN_LOADING_MS}, so a fast query does not flash it.
   *
   * @remarks
   * A load that finishes inside that window leaves the spinner up and hides nothing: `canHide` is
   * still false, and the timer takes it down when it fires. Only a load still running when the timer
   * fires, or one that finishes after it, is hidden here.
   *
   * @param loading - whether a query is in flight
   */
  function trackLoading(loading: boolean): void {
    if (loading) {
      set(showLoading, true);
      set(canHide, false);
      startMinLoading();
    }
    else if (get(canHide)) {
      set(showLoading, false);
    }
  }

  watch(isLoading, trackLoading);

  const { pause, resume } = useIntervalFn(() => {
    startPromise(reloadAll());
  }, 10_000, { immediate: false });

  watch(hasRemediatingRows, (remediating) => {
    if (remediating)
      resume();
    else
      pause();
  });

  useDataIssuesAutoReload(reloadAll);

  const { detect, detectFailure, detecting } = useDataIssuesDetection(reloadAll);

  const { detailBusy: drawerBusy, detailFailure: drawerFailure, ...surfaceActions } = useDataIssueSurfaceActions(
    reloadAll,
    () => get(state).data,
    async (target) => {
      await router.push(target);
    },
  );

  return {
    ...surfaceActions,
    activeStates,
    clearFilters,
    clearPnlScope,
    collection: state,
    confirmedActive,
    confirmedCount,
    counts,
    detect,
    detectFailure,
    detecting,
    dismissInlinePanels,
    drawerBusy,
    drawerFailure,
    fetchIssue,
    fields,
    hasActiveFilters,
    healthError,
    healthFailed,
    isAllClear,
    isChecking,
    isEmpty,
    isSummaryReady,
    isWaitingForProcessing,
    modelFilters,
    modelPagination,
    pnlScope,
    pnlScopeRangeLabel,
    processingStatus,
    processNow,
    reloadAll,
    selectConfirmed,
    selectState,
    showLoading: readonly(showLoading),
    showWaitingForProcessing,
    summaryFailed,
  };
}
