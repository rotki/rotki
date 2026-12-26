import type { RouteLocationRaw } from 'vue-router';
import type { RequestFailure } from '@/modules/core/api/request-result';
import type { FieldDef } from '@/modules/core/table/pill/core/types';
import type { Filters } from '@/modules/history/data-issues/data-issue-filter-keys';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { DataIssuesProcessingSnapshot, UseDataIssuesHealthReturn } from '@/modules/history/data-issues/use-data-issues-health';
import { startPromise } from '@shared/utils';
import { useScroll, useVirtualList, type UseVirtualListReturn } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, watch } from 'vue';
import { panelFilterFields } from '@/modules/history/data-issues/data-issues-panel-utils';
import { dataIssuesRoute } from '@/modules/history/data-issues/transforms';
import { useDataIssueFields } from '@/modules/history/data-issues/use-data-issue-fields';
import { useDataIssueSurfaceActions, type UseDataIssueSurfaceActionsReturn } from '@/modules/history/data-issues/use-data-issue-surface-actions';
import { type PanelRow, useDataIssuesPanelList } from '@/modules/history/data-issues/use-data-issues-panel-list';
import { useDataIssuesPanelPolling } from '@/modules/history/data-issues/use-data-issues-panel-polling';
import { useDataIssuesPanelSelection } from '@/modules/history/data-issues/use-data-issues-panel-selection';

/** Fixed, because the card is `h-full` and distributes its own rows with flex. */
const CARD_HEIGHT = 159;

/** The `pb-2` on each row wrapper in the panel; the two only agree if they are changed together. */
const ROW_GAP = 8;

/** The height of one virtual list row: a card plus the gap below it. */
export const ITEM_HEIGHT = CARD_HEIGHT + ROW_GAP;

interface UseDataIssuesPanelReturn extends UseDataIssueSurfaceActionsReturn {
  allIssuesRoute: RouteLocationRaw;
  /** The last load's failure, cleared when the next load starts. */
  error: Readonly<Ref<RequestFailure | undefined>>;
  healthError: UseDataIssuesHealthReturn['healthError'];
  healthFailed: UseDataIssuesHealthReturn['healthFailed'];
  isEmpty: ComputedRef<boolean>;
  isHealthCurrent: ComputedRef<boolean>;
  isWaitingForProcessing: ComputedRef<boolean>;
  loadedOnce: Readonly<Ref<boolean>>;
  loading: Readonly<Ref<boolean>>;
  loadingMore: Readonly<Ref<boolean>>;
  panelFields: FieldDef[];
  processingStatus: ComputedRef<DataIssuesProcessingSnapshot>;
  processNow: () => Promise<void>;
  refreshList: () => Promise<void>;
  reloadAll: () => Promise<void>;
  selectedSpamAssessment: ComputedRef<PanelRow['spamAssessment']>;
  clearSelection: () => Promise<void>;
  goToEvent: (target: RouteLocationRaw) => Promise<void>;
  hasActiveSelection: ComputedRef<boolean>;
  isActiveRow: (row: PanelRow) => boolean;
  onResolveFromCard: (issue: DataIssue) => void;
  /** Bound on the scrolling container, exactly as `useVirtualList` returns it. */
  containerProps: UseVirtualListReturn<PanelRow>['containerProps'];
  /** The rows inside the visible window, with their index in the full list. */
  visibleRows: UseVirtualListReturn<PanelRow>['list'];
  wrapperProps: UseVirtualListReturn<PanelRow>['wrapperProps'];
}

/**
 * The inbox panel's list, its per-issue actions, the event highlight and the polling, rendered
 * through a virtual list that loads the next page at the bottom.
 *
 * @param panelFilters - the pill filters the list is read with
 */
export function useDataIssuesPanel(panelFilters: MaybeRefOrGetter<Filters>): UseDataIssuesPanelReturn {
  const panelFields = panelFilterFields(useDataIssueFields());

  const {
    error,
    hasRemediatingRows,
    healthError,
    healthFailed,
    isEmpty,
    isHealthCurrent,
    isWaitingForProcessing,
    loadedOnce,
    loading,
    loadingMore,
    loadMore,
    processingStatus,
    processNow,
    refreshList,
    reloadAll,
    rows,
  } = useDataIssuesPanelList(panelFilters);

  const { clearSelection, goToEvent, hasActiveSelection, isActiveRow } = useDataIssuesPanelSelection();

  const surfaceActions = useDataIssueSurfaceActions(
    reloadAll,
    () => get(rows).map(({ issue }) => issue),
    goToEvent,
  );

  const selectedSpamAssessment = computed<PanelRow['spamAssessment']>(() => {
    const selected = get(surfaceActions.modelSelectedIssue);
    return selected ? get(rows).find(row => row.issue.id === selected.id)?.spamAssessment : undefined;
  });

  useDataIssuesPanelPolling(hasRemediatingRows, reloadAll, refreshList);

  /**
   * Opens the resolve dialog on the issue whose card was acted on.
   *
   * @remarks
   * The two steps are ordered, not incidental. The dialog reads the selected-issue model rather
   * than taking an argument, so the selection has to be in place before the request; the other way
   * round opens it on whatever was selected before, or on nothing at all.
   */
  function onResolveFromCard(issue: DataIssue): void {
    set(surfaceActions.modelSelectedIssue, issue);
    surfaceActions.onResolveRequest();
  }

  // Only the visible window mounts: every card resolves an asset icon and runs its own observers.
  const { containerProps, list: visibleRows, wrapperProps } = useVirtualList(rows, {
    itemHeight: ITEM_HEIGHT,
    overscan: 4,
  });

  /**
   * Loads the next page once the user reaches the bottom of the cards already rendered.
   *
   * @remarks
   * Driven by scroll position rather than by the last visible index, which can loop: rendering the
   * new page moves that index, which requests another page.
   */
  function loadMoreAtBottom(atBottom: boolean): void {
    if (atBottom)
      startPromise(loadMore());
  }

  const { arrivedState } = useScroll(containerProps.ref);
  watch(() => arrivedState.bottom, loadMoreAtBottom);

  return {
    ...surfaceActions,
    allIssuesRoute: dataIssuesRoute(),
    clearSelection,
    containerProps,
    error,
    goToEvent,
    hasActiveSelection,
    healthError,
    healthFailed,
    isActiveRow,
    isEmpty,
    isHealthCurrent,
    isWaitingForProcessing,
    loadedOnce,
    loading,
    loadingMore,
    onResolveFromCard,
    panelFields,
    processingStatus,
    processNow,
    refreshList,
    reloadAll,
    selectedSpamAssessment,
    visibleRows,
    wrapperProps,
  };
}
