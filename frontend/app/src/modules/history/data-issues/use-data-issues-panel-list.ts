import type { RouteLocationRaw } from 'vue-router';
import type { SpamAssessment } from '@/modules/assets/spam/use-spam-assessments';
import type { Filters } from '@/modules/history/data-issues/data-issue-filter-keys';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { IssueDescription } from '@/modules/history/data-issues/types';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, readonly, type Ref, ref, shallowReadonly, shallowRef, toValue } from 'vue';
import { isRequestFailure, type RequestFailure } from '@/modules/core/api/request-result';
import { IssueState } from '@/modules/history/data-issues/constants';
import { buildPanelPayload, PANEL_PAGE_SIZE } from '@/modules/history/data-issues/data-issues-panel-utils';
import { describeIssue } from '@/modules/history/data-issues/transforms';
import { useDataIssues } from '@/modules/history/data-issues/use-data-issues';
import { type DataIssuesProcessingSnapshot, useDataIssuesHealth } from '@/modules/history/data-issues/use-data-issues-health';
import { useDataIssuesSpamAssessments } from '@/modules/history/data-issues/use-data-issues-spam-assessments';
import { useDataIssuesSummary } from '@/modules/history/data-issues/use-data-issues-summary';
import { useIssueEventRoute } from '@/modules/history/data-issues/use-issue-retry-state';

/** One rendered card: the issue plus everything derived from it for display. */
export interface PanelRow {
  issue: DataIssue;
  description: IssueDescription;
  eventRoute: RouteLocationRaw | undefined;
  spamAssessment?: SpamAssessment;
}

interface UseDataIssuesPanelListReturn {
  /** The last load's failure, cleared when the next load starts. */
  error: Readonly<Ref<RequestFailure | undefined>>;
  healthError: ReturnType<typeof useDataIssuesHealth>['healthError'];
  healthFailed: ReturnType<typeof useDataIssuesHealth>['healthFailed'];
  isHealthCurrent: ComputedRef<boolean>;
  isWaitingForProcessing: ComputedRef<boolean>;
  loadedOnce: Readonly<Ref<boolean>>;
  loading: Readonly<Ref<boolean>>;
  loadingMore: Readonly<Ref<boolean>>;
  processingStatus: ComputedRef<DataIssuesProcessingSnapshot>;
  rows: ComputedRef<PanelRow[]>;
  isEmpty: ComputedRef<boolean>;
  hasRemediatingRows: ComputedRef<boolean>;
  processNow: () => Promise<void>;
  refreshList: () => Promise<void>;
  loadMore: () => Promise<void>;
  reloadAll: () => Promise<void>;
}

/**
 * The panel's paged issue list: one page at a time, appending as the user scrolls.
 * `reloadAll` refreshes the list, badge summary, and accounting health together, so every caller
 * that changes an issue keeps them in step from a single place.
 */
export function useDataIssuesPanelList(filters: MaybeRefOrGetter<Filters>): UseDataIssuesPanelListReturn {
  const { fetchData } = useDataIssues();
  const { refreshSummary } = useDataIssuesSummary();
  const {
    healthError,
    healthFailed,
    isHealthCurrent,
    isWaitingForProcessing,
    processingStatus,
    processNow,
    refreshHealth,
  } = useDataIssuesHealth();
  const issueEventRoute = useIssueEventRoute();

  const issues = ref<DataIssue[]>([]);
  const loadedOnce = shallowRef<boolean>(false);
  const loading = shallowRef<boolean>(false);
  const loadingMore = shallowRef<boolean>(false);
  const offset = shallowRef<number>(0);
  const total = shallowRef<number>(0);
  const error = shallowRef<RequestFailure>();

  const canLoadMore = computed<boolean>(() => get(issues).length < get(total));
  const isEmpty = computed<boolean>(() => get(issues).length === 0);

  const hasRemediatingRows = computed<boolean>(() =>
    get(issues).some(issue => issue.state === IssueState.AUTO_REMEDIATING));

  const { getSpamAssessment } = useDataIssuesSpamAssessments(issues);

  const rows = computed<PanelRow[]>(() => get(issues).map(issue => ({
    description: describeIssue(issue),
    eventRoute: issueEventRoute(issue),
    issue,
    spamAssessment: getSpamAssessment(issue.asset),
  })));

  async function loadList(append: boolean): Promise<void> {
    const busy = append ? loadingMore : loading;
    set(busy, true);
    set(error, undefined);

    const result = await fetchData(buildPanelPayload(toValue(filters), get(offset)));
    set(busy, false);

    if (!result.ok) {
      if (isRequestFailure(result.error))
        set(error, result.error);
      return;
    }

    const collection = result.value;
    set(issues, append ? [...get(issues), ...collection.data] : collection.data);
    set(total, collection.found);
  }

  /** Reloads from the first page, replacing the current list (on mount, filter change, refresh). */
  async function refreshList(): Promise<void> {
    set(offset, 0);
    await loadList(false);
  }

  /** Appends the next page; guarded so overlapping scroll events do not double-fetch. */
  async function loadMore(): Promise<void> {
    if (get(loading) || get(loadingMore) || !get(canLoadMore))
      return;
    set(offset, get(offset) + PANEL_PAGE_SIZE);
    await loadList(true);
  }

  async function reloadAll(): Promise<void> {
    try {
      await Promise.all([refreshList(), refreshSummary(), refreshHealth()]);
    }
    finally {
      set(loadedOnce, true);
    }
  }

  return {
    error: shallowReadonly(error),
    hasRemediatingRows,
    healthError,
    healthFailed,
    isEmpty,
    isHealthCurrent,
    isWaitingForProcessing,
    loadedOnce: readonly(loadedOnce),
    loading: readonly(loading),
    loadingMore: readonly(loadingMore),
    loadMore,
    processingStatus,
    processNow,
    refreshList,
    reloadAll,
    rows,
  };
}
