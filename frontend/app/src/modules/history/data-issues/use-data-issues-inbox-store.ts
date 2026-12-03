import { get, set } from '@vueuse/shared';
import { acceptHMRUpdate, defineStore } from 'pinia';
import { computed, ref } from 'vue';
import { IssueState } from '@/modules/history/data-issues/constants';
import { PinnedNames } from '@/modules/session/types';
import { usePinnedPanel } from '@/modules/shell/pinned/use-pinned-panel';

export type StateCounts = Record<IssueState, number>;

export function emptyCounts(): StateCounts {
  return {
    [IssueState.OPEN]: 0,
    [IssueState.AUTO_REMEDIATING]: 0,
    [IssueState.UNRESOLVED]: 0,
    [IssueState.RESOLVED]: 0,
    [IssueState.DISMISSED]: 0,
  };
}

/**
 * Shared summary state for the data issues inbox. Both the top-bar indicator
 * (badge) and the inbox panel read counts from here so the badge and the panel
 * never disagree. The async refresh lives in `useDataIssuesSummary`; this store
 * stays sync-only and just holds state and a setter.
 */
export const useDataIssuesInboxStore = defineStore('history/data-issues-inbox', () => {
  const counts = ref<StateCounts>(emptyCounts());
  const baselineTotal = ref<number>(0);
  const confirmedCount = ref<number>(0);
  /** The last summary refresh failed, so the counts are the previous ones and a 0 is not all clear. */
  const summaryFailed = ref<boolean>(false);
  /** Counter bumped whenever issues change outside the inbox (e.g. marking tokens as spam). */
  const issuesInvalidated = ref<number>(0);
  /** Assets whose issues were removed in the latest invalidation, so open drawers can close. */
  const lastRemovedAssets = ref<readonly string[]>([]);
  /** Number of mounted, active data-issues views currently listening to invalidations. */
  const activeReloadListeners = ref<number>(0);

  /** Issues awaiting the user: open + needs-attention. Auto-remediating issues
   * are in progress and need no action, so they are intentionally excluded. */
  const actionableCount = computed<number>(() =>
    get(counts)[IssueState.OPEN] + get(counts)[IssueState.UNRESOLVED]);

  const hasActiveReloadListeners = computed<boolean>(() => get(activeReloadListeners) > 0);

  function incrementReloadListeners(): void {
    set(activeReloadListeners, get(activeReloadListeners) + 1);
  }

  function decrementReloadListeners(): void {
    set(activeReloadListeners, Math.max(0, get(activeReloadListeners) - 1));
  }

  function setSummary(newCounts: StateCounts, baseline: number, confirmed = 0): void {
    set(counts, newCounts);
    set(baselineTotal, baseline);
    set(confirmedCount, confirmed);
    set(summaryFailed, false);
  }

  function markSummaryFailed(): void {
    set(summaryFailed, true);
  }

  /**
   * Signals mounted data-issues views that persisted issues changed outside their own actions.
   *
   * @param removedAssets - Assets whose issues were deleted (e.g. marked as spam), so any open
   * detail surface showing one of them can close cleanly.
   */
  function notifyIssuesChanged(removedAssets: readonly string[] = []): void {
    set(lastRemovedAssets, [...removedAssets]);
    set(issuesInvalidated, get(issuesInvalidated) + 1);
  }

  /** Removes the pinned-rail copy of the inbox. Called when the dedicated
   * data-issues page is shown, so the same list is not displayed twice.
   * Only the data-issues tab is removed; unrelated pinned panels are left alone. */
  function dismissInlinePanels(): void {
    usePinnedPanel(PinnedNames.DATA_ISSUES).unpin();
  }

  return {
    actionableCount,
    activeReloadListeners,
    baselineTotal,
    confirmedCount,
    counts,
    decrementReloadListeners,
    dismissInlinePanels,
    hasActiveReloadListeners,
    incrementReloadListeners,
    issuesInvalidated,
    lastRemovedAssets,
    markSummaryFailed,
    notifyIssuesChanged,
    setSummary,
    summaryFailed,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(useDataIssuesInboxStore, import.meta.hot));
