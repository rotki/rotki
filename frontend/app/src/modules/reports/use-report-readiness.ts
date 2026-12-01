import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { ReportReadiness } from '@/modules/reports/readiness-types';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, onMounted, readonly, ref, type Ref, shallowReadonly, shallowRef, toValue, watch } from 'vue';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { toRequestError } from '@/modules/core/api/request-result';
import { watchDebounced } from '@/modules/core/common/async/scoped-timers';
import { isAccountingUpdateEnabled } from '@/modules/core/common/feature-flags';
import { useDataIssuesApi } from '@/modules/history/data-issues/api/use-data-issues-api';
import { IssueKind, NON_TERMINAL_STATES } from '@/modules/history/data-issues/constants';
import { sortIssuesByImpact } from '@/modules/history/data-issues/pnl-transforms';
import { useDataIssuesAutoReload } from '@/modules/history/data-issues/use-data-issues-auto-reload';
import { useDataIssuesSummary } from '@/modules/history/data-issues/use-data-issues-summary';
import { useReportsApi } from '@/modules/reports/use-reports-api';

const CHECKLIST_ISSUE_LIMIT = 100;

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
  readonly enabled: boolean;
  readonly error: Readonly<Ref<unknown>>;
  readonly groupedIssues: ComputedRef<IssueGroup[]>;
  readonly issuesError: Readonly<Ref<unknown>>;
  readonly issuesLoading: Readonly<Ref<boolean>>;
  readonly loading: Readonly<Ref<boolean>>;
  readonly modelExpanded: Ref<boolean>;
  readonly readiness: Readonly<Ref<ReportReadiness | undefined>>;
  readonly refresh: () => Promise<void>;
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

/**
 * Fetches PnL report readiness for `[startTs, endTs]` and lazily loads open issues (`<= endTs`)
 * grouped by `IssueKind` and sorted by impact/timestamp when the checklist is expanded.
 */
export function useReportReadiness(options: UseReportReadinessOptions): UseReportReadinessReturn {
  const enabled = isAccountingUpdateEnabled();
  const { fetchReportReadiness } = useReportsApi();
  const { listIssues } = useDataIssuesApi();
  const { refreshSummary } = useDataIssuesSummary();

  const readiness = ref<ReportReadiness>();
  const issues = ref<DataIssue[]>([]);
  const issuesLoaded = shallowRef<boolean>(false);
  const loading = shallowRef<boolean>(enabled);
  const issuesLoading = shallowRef<boolean>(false);
  const error = shallowRef<unknown>();
  const issuesError = shallowRef<unknown>();
  const modelExpanded = shallowRef<boolean>(false);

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

    const byKind = new Map<IssueKind, DataIssue[]>();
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
          issues: sortIssuesByImpact(list),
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

  async function loadIssues(): Promise<void> {
    if (!enabled)
      return;

    const seq = ++issuesRequestSeq;
    set(issuesLoading, true);
    set(issuesError, undefined);
    const toTimestamp = resolveIssuesToTimestamp(get(readiness)?.evaluatedThroughTs, toValue(options.endTs));
    const result = await listIssues({
      limit: CHECKLIST_ISSUE_LIMIT,
      offset: 0,
      state: [...NON_TERMINAL_STATES],
      ...(toTimestamp !== undefined ? { toTimestamp } : {}),
    });
    if (seq !== issuesRequestSeq)
      return;

    set(issuesLoading, false);

    if (result.ok) {
      set(issues, result.value.data);
      set(issuesLoaded, true);
    }
    else if (!isRequestCancellation(result.error.cause)) {
      set(issuesError, toRequestError(result.error.cause ?? result.error));
    }
  }

  async function loadReadiness(): Promise<boolean> {
    if (!enabled)
      return false;

    const startTs = toValue(options.startTs);
    const endTs = toValue(options.endTs);
    if (isInvertedRange(startTs, endTs)) {
      ++readinessRequestSeq;
      set(error, undefined);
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

  const rangeSource = [
    (): number | undefined => toValue(options.startTs),
    (): number | undefined => toValue(options.endTs),
  ] as const;

  watch(modelExpanded, (expanded) => {
    if (expanded && (get(readiness)?.openIssuesCount ?? 0) > 0)
      startPromise(loadIssues());
  });

  watch(rangeSource, () => {
    if (!enabled)
      return;

    ++readinessRequestSeq;
    set(loading, true);
    set(error, undefined);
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
    enabled,
    error: shallowReadonly(error),
    groupedIssues,
    issuesError: shallowReadonly(issuesError),
    issuesLoading: readonly(issuesLoading),
    loading: readonly(loading),
    modelExpanded,
    readiness: shallowReadonly(readiness),
    refresh,
  };
}
