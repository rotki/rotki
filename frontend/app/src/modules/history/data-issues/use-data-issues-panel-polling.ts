import { startPromise } from '@shared/utils';
import { useIntervalFn } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { type MaybeRefOrGetter, onActivated, onDeactivated, onScopeDispose, shallowRef, toValue, watch } from 'vue';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';
import { useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';
import { useSyncCompleted } from '@/modules/shell/sync-progress/use-sync-completed';

/** How often the panel re-reads the list while auto-remediation is running. */
const POLL_INTERVAL = 10_000;

/**
 * Keeps the panel's list fresh without letting a backgrounded panel hit the network.
 *
 * Three triggers reload it: a slow poll while any row is auto-remediating, the completion of a
 * history sync, a historical balance processing or a current balance detection (so the inbox
 * reflects freshly detected issues, or the all-clear shield, without waiting for the poll or a
 * manual refresh), and the end of an auto-remediation run, which is what resolves or re-states
 * the rows. Balance investigations update the evidence in the list alone.
 *
 * All are gated on activation, because under `<KeepAlive>` a hidden panel keeps its reactivity
 * live. A completion that arrives while hidden is not dropped: it is recorded and caught up the
 * next time the panel is shown.
 */
export function useDataIssuesPanelPolling(
  hasRemediatingRows: MaybeRefOrGetter<boolean>,
  reload: () => Promise<void>,
  refreshList: () => Promise<void>,
): void {
  const { syncCompleted } = useSyncCompleted();
  const {
    currentBalanceDetectionCompleted,
    historicalBalanceProcessingCompleted,
    historicalBalanceProcessingFailed,
  } = storeToRefs(useHistoricalBalanceProcessingStore());
  const { investigationsCompleted, remediationCompleted } = storeToRefs(useDataIssueRemediationStore());
  const inboxStore = useDataIssuesInboxStore();
  const { issuesInvalidated } = storeToRefs(inboxStore);
  const { pause, resume } = useIntervalFn(() => {
    startPromise(reload());
  }, POLL_INTERVAL, { immediate: false });

  let listening = true;
  inboxStore.incrementReloadListeners();

  const active = shallowRef<boolean>(true);
  const pendingRefresh = shallowRef<boolean>(false);

  function syncPolling(): void {
    if (get(active) && toValue(hasRemediatingRows))
      resume();
    else
      pause();
  }

  watch(() => toValue(hasRemediatingRows), syncPolling);

  function refreshWhenActive(refresh: () => Promise<void>): void {
    if (get(active))
      startPromise(refresh());
    else
      set(pendingRefresh, true);
  }

  watch(investigationsCompleted, () => refreshWhenActive(refreshList));
  watch(syncCompleted, () => refreshWhenActive(reload));

  watch([
    historicalBalanceProcessingCompleted,
    historicalBalanceProcessingFailed,
    currentBalanceDetectionCompleted,
    remediationCompleted,
    issuesInvalidated,
  ], () => refreshWhenActive(reload));

  onActivated(() => {
    set(active, true);
    if (!listening) {
      listening = true;
      inboxStore.incrementReloadListeners();
    }
    syncPolling();
    if (get(pendingRefresh)) {
      set(pendingRefresh, false);
      startPromise(reload());
    }
  });

  onDeactivated(() => {
    set(active, false);
    if (listening) {
      listening = false;
      inboxStore.decrementReloadListeners();
    }
    pause();
  });

  onScopeDispose(() => {
    if (listening) {
      listening = false;
      inboxStore.decrementReloadListeners();
    }
  });
}
