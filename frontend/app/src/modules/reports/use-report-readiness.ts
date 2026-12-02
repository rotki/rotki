import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { ReportReadiness } from '@/modules/reports/readiness-types';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, type MaybeRefOrGetter, onMounted, readonly, ref, type Ref, shallowReadonly, shallowRef, toValue, watch } from 'vue';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { toRequestError } from '@/modules/core/api/request-result';
import { watchDebounced } from '@/modules/core/common/async/scoped-timers';
import { isAccountingUpdateEnabled } from '@/modules/core/common/feature-flags';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useHistoricalBalances } from '@/modules/history/balances/use-historical-balances';
import { useDataIssuesApi } from '@/modules/history/data-issues/api/use-data-issues-api';
import { type DataIssueKind, IssueKind, NON_TERMINAL_STATES } from '@/modules/history/data-issues/constants';
import { useDataIssuesAutoReload } from '@/modules/history/data-issues/use-data-issues-auto-reload';
import { useDataIssuesSummary } from '@/modules/history/data-issues/use-data-issues-summary';
import { useReportsApi } from '@/modules/reports/use-reports-api';

const CHECKLIST_GROUP_LIMIT = 5;
const CHECKLIST_HISTORY_STATE_KEY = 'reportReadinessChecklistExpanded';

/** Display order for grouped issues in the checklist: PnL blockers first, then balance issues. */
const KIND_DISPLAY_ORDER: readonly IssueKind[] = [
  IssueKind.MISSING_PRICE,
  IssueKind.MISSING_COST_BASIS,
  IssueKind.INCOMPLETE_SWAP,
  IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
  IssueKind.NEGATIVE_BALANCE,
  IssueKind.INVALID_EVENT_AMOUNT,
  IssueKind.CURRENT_BALANCE_MISMATCH,
  IssueKind.REBASING_TOKEN,
  IssueKind.UNMATCHED_BRIDGE,
] as const;

export interface IssueGroup {
  readonly kind: IssueKind;
  readonly issues: DataIssue[];
  readonly totalCount: number;
}

interface UseReportReadinessOptions {
  /** Optional lower period bound in unix seconds. */
  readonly startTs?: MaybeRefOrGetter<number | undefined>;
  /** Optional upper period bound in unix seconds; open issues through this bound block readiness. */
  readonly endTs?: MaybeRefOrGetter<number | undefined>;
}

interface UseReportReadinessReturn {
  readonly clearUpdateCostBasisError: () => void;
  readonly enabled: boolean;
  readonly error: Readonly<Ref<unknown>>;
  readonly groupedIssues: ComputedRef<IssueGroup[]>;
  /** The period starts after it ends, so there is nothing to check. */
  readonly invertedRange: ComputedRef<boolean>;
  readonly isCostBasisRunning: ComputedRef<boolean>;
  readonly issuesError: Readonly<Ref<unknown>>;
  readonly issuesLoading: Readonly<Ref<boolean>>;
  readonly loading: Readonly<Ref<boolean>>;
  readonly modelExpanded: Ref<boolean>;
  readonly readiness: Readonly<Ref<ReportReadiness | undefined>>;
  readonly refresh: () => Promise<void>;
  readonly updateCostBasis: () => Promise<void>;
  readonly updateCostBasisError: Readonly<Ref<unknown>>;
}

function isInvertedRange(startTs: number | undefined, endTs: number | undefined): boolean {
  return startTs !== undefined && endTs !== undefined && startTs > 0 && endTs > 0 && startTs > endTs;
}

function resolveIssuesToTimestamp(
  evaluatedThroughTs: number | null | undefined,
  endTs: number | undefined,
): number | undefined {
  if (evaluatedThroughTs !== null && evaluatedThroughTs !== undefined)
    return evaluatedThroughTs;
  return endTs !== undefined && endTs > 0 ? endTs * 1000 : undefined;
}

function compareChecklistIssues(left: DataIssue, right: DataIssue): number {
  if (right.tsEnd !== left.tsEnd)
    return right.tsEnd - left.tsEnd;
  return right.id - left.id;
}

function readPersistedExpanded(): boolean {
  if (typeof window === 'undefined')
    return false;
  const state: unknown = window.history.state;
  return typeof state === 'object' && state !== null && Reflect.get(state, CHECKLIST_HISTORY_STATE_KEY) === true;
}

function writePersistedExpanded(expanded: boolean): void {
  if (typeof window === 'undefined')
    return;
  const current: unknown = window.history.state;
  const base = typeof current === 'object' && current !== null ? { ...current } : {};
  window.history.replaceState({ ...base, [CHECKLIST_HISTORY_STATE_KEY]: expanded }, '');
}

/**
 * Fetches PnL report readiness for `[startTs, endTs]` and lazily loads up to
 * {@link CHECKLIST_GROUP_LIMIT} open issues per non-empty `IssueKind` (`<= endTs`) when the
 * checklist is expanded.
 */
export function useReportReadiness(options: UseReportReadinessOptions): UseReportReadinessReturn {
  const enabled = isAccountingUpdateEnabled();
  const { fetchReportReadiness } = useReportsApi();
  const { listIssues } = useDataIssuesApi();
  const { refreshSummary } = useDataIssuesSummary();
  const { triggerHistoricalBalancesProcessing } = useHistoricalBalances();
  const { processingPhase } = storeToRefs(useHistoricalBalanceProcessingStore());

  const readiness = ref<ReportReadiness>();
  const issues = ref<DataIssue[]>([]);
  const issuesLoaded = shallowRef<boolean>(false);
  const loading = shallowRef<boolean>(enabled);
  const issuesLoading = shallowRef<boolean>(false);
  const updatingCostBasis = shallowRef<boolean>(false);
  const error = shallowRef<unknown>();
  const issuesError = shallowRef<unknown>();
  const updateCostBasisError = shallowRef<unknown>();
  const modelExpanded = shallowRef<boolean>(readPersistedExpanded());

  const isCostBasisRunning = computed<boolean>(() => get(processingPhase) !== undefined || get(updatingCostBasis));

  function clearUpdateCostBasisError(): void {
    set(updateCostBasisError, undefined);
  }

  let readinessRequestSeq = 0;
  let issuesRequestSeq = 0;

  function clearIssues(): void {
    ++issuesRequestSeq;
    set(issues, []);
    set(issuesLoaded, false);
    set(issuesError, undefined);
    set(issuesLoading, false);
  }

  const groupedIssues = computed<IssueGroup[]>(() => {
    if (!get(issuesLoaded))
      return [];

    const byKind = new Map<DataIssueKind, DataIssue[]>();
    for (const issue of get(issues)) {
      const existing = byKind.get(issue.kind);
      if (existing)
        existing.push(issue);
      else
        byKind.set(issue.kind, [issue]);
    }

    const counts = get(readiness)?.openIssuesByKind ?? {};
    const groups: IssueGroup[] = [];
    for (const kind of KIND_DISPLAY_ORDER) {
      const list = byKind.get(kind) ?? [];
      const totalCount = Math.max(counts[kind] ?? 0, list.length);
      if (totalCount > 0) {
        groups.push({
          issues: [...list].sort(compareChecklistIssues).slice(0, CHECKLIST_GROUP_LIMIT),
          kind,
          totalCount,
        });
      }
    }
    return groups;
  });

  function clearIssuesIfPeriodChanged(
    result: ReportReadiness,
    previousEvaluatedThroughTs: number | null | undefined,
  ): void {
    if (result.openIssuesCount === 0 || result.evaluatedThroughTs !== previousEvaluatedThroughTs)
      clearIssues();
  }

  /** One query per kind the checklist shows; a kind it does not show is never fetched. */
  function buildIssueQueries(): Array<{ kind: IssueKind[]; limit: number; offset: number; state: typeof NON_TERMINAL_STATES[number][]; toTimestamp?: number }> {
    const counts = get(readiness)?.openIssuesByKind ?? {};
    const toTimestamp = resolveIssuesToTimestamp(get(readiness)?.evaluatedThroughTs, toValue(options.endTs));
    return KIND_DISPLAY_ORDER
      .filter(kind => (counts[kind] ?? 0) > 0)
      .map(kind => ({
        kind: [kind],
        limit: CHECKLIST_GROUP_LIMIT,
        offset: 0,
        state: [...NON_TERMINAL_STATES],
        ...(toTimestamp !== undefined ? { toTimestamp } : {}),
      }));
  }

  /**
   * Loads the checklist's rows, one request per kind.
   *
   * @remarks
   * A kind whose request failed loses its old rows rather than showing them beside the error, and
   * the kinds that loaded show theirs. The first failure is named once above the groups. A
   * cancellation names nothing and changes nothing, since it says nothing about the issues.
   */
  async function loadIssues(): Promise<void> {
    if (!enabled)
      return;

    const seq = ++issuesRequestSeq;
    set(issuesLoading, true);
    set(issuesError, undefined);
    const results = await Promise.all(buildIssueQueries().map(async query => listIssues(query)));
    if (seq !== issuesRequestSeq)
      return;

    set(issuesLoading, false);

    const failure = results.find(result => !result.ok && !isRequestCancellation(result.error.cause));
    if (failure && !failure.ok)
      set(issuesError, toRequestError(failure.error.cause ?? failure.error));
    else if (results.some(result => !result.ok))
      return;

    set(issues, results.flatMap(result => (result.ok ? result.value.data : [])));
    set(issuesLoaded, true);
  }

  async function loadReadiness(): Promise<boolean> {
    if (!enabled)
      return false;

    const startTs = toValue(options.startTs);
    const endTs = toValue(options.endTs);
    if (isInvertedRange(startTs, endTs)) {
      ++readinessRequestSeq;
      set(error, undefined);
      set(readiness, undefined);
      clearIssues();
      set(loading, false);
      return false;
    }

    const seq = ++readinessRequestSeq;
    set(loading, true);
    set(error, undefined);
    try {
      const previousEvaluatedThroughTs = get(readiness)?.evaluatedThroughTs;
      const result = await fetchReportReadiness({
        fromTimestamp: startTs,
        toTimestamp: endTs,
      });
      if (seq !== readinessRequestSeq)
        return false;

      set(readiness, result);
      clearIssuesIfPeriodChanged(result, previousEvaluatedThroughTs);
      return true;
    }
    catch (error_: unknown) {
      if (seq !== readinessRequestSeq || isRequestCancellation(error_))
        return false;
      set(error, error_);
      return false;
    }
    finally {
      if (seq === readinessRequestSeq)
        set(loading, false);
    }
  }

  async function refresh(): Promise<void> {
    if (!enabled)
      return;

    const loaded = await loadReadiness();
    if (loaded && get(modelExpanded) && (get(readiness)?.openIssuesCount ?? 0) > 0)
      await loadIssues();
  }

  async function refreshWithSummary(): Promise<void> {
    await Promise.all([refresh(), refreshSummary()]);
  }

  async function updateCostBasis(): Promise<void> {
    if (!enabled || get(isCostBasisRunning))
      return;

    set(updatingCostBasis, true);
    set(updateCostBasisError, undefined);
    try {
      const started = await triggerHistoricalBalancesProcessing();
      if (started)
        await refresh();
    }
    catch (error_: unknown) {
      if (!isRequestCancellation(error_))
        set(updateCostBasisError, error_);
    }
    finally {
      set(updatingCostBasis, false);
    }
  }

  const invertedRange = computed<boolean>(() => enabled && isInvertedRange(toValue(options.startTs), toValue(options.endTs)));

  const rangeSource = [
    (): number | undefined => toValue(options.startTs),
    (): number | undefined => toValue(options.endTs),
  ] as const;

  watch(modelExpanded, (expanded) => {
    writePersistedExpanded(expanded);
    if (expanded && (get(readiness)?.openIssuesCount ?? 0) > 0)
      startPromise(loadIssues());
  });

  watch(rangeSource, () => {
    if (!enabled)
      return;

    ++readinessRequestSeq;
    set(loading, true);
    set(error, undefined);
    set(readiness, undefined);
    set(updateCostBasisError, undefined);
    clearIssues();
  });

  watchDebounced(
    rangeSource,
    () => {
      startPromise(refresh());
    },
    { debounce: 200 },
  );

  if (enabled)
    useDataIssuesAutoReload(refreshWithSummary);

  onMounted(() => {
    startPromise(refresh());
  });

  return {
    clearUpdateCostBasisError,
    enabled,
    error: shallowReadonly(error),
    groupedIssues,
    invertedRange,
    isCostBasisRunning,
    issuesError: shallowReadonly(issuesError),
    issuesLoading: readonly(issuesLoading),
    loading: readonly(loading),
    modelExpanded,
    readiness: shallowReadonly(readiness),
    refresh,
    updateCostBasis,
    updateCostBasisError: shallowReadonly(updateCostBasisError),
  };
}
