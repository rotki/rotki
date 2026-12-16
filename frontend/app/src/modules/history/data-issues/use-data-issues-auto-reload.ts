import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, onScopeDispose, shallowRef, watch } from 'vue';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';
import { useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';
import { useSyncCompleted } from '@/modules/shell/sync-progress/use-sync-completed';

/**
 * Reloads the issues when something that changes them has finished.
 *
 * @remarks
 * A finished sync, a finished historical balance processing and a finished current balance
 * detection are what detect new issues; a finished auto-remediation run resolves or re-states
 * them; and external mutations such as marking tokens as spam remove their persisted issues.
 *
 * @param reload - reloads the list and its summary
 */
export function useDataIssuesAutoReload(reload: () => Promise<void>): void {
  const {
    currentBalanceDetectionCompleted,
    historicalBalanceProcessingCompleted,
    historicalBalanceProcessingFailed,
  } = storeToRefs(useHistoricalBalanceProcessingStore());
  const { remediationCompleted } = storeToRefs(useDataIssueRemediationStore());
  const inboxStore = useDataIssuesInboxStore();
  const { issuesInvalidated } = storeToRefs(inboxStore);
  const { syncCompleted } = useSyncCompleted();

  inboxStore.incrementReloadListeners();
  onScopeDispose(() => inboxStore.decrementReloadListeners());

  watch([
    syncCompleted,
    historicalBalanceProcessingCompleted,
    historicalBalanceProcessingFailed,
    currentBalanceDetectionCompleted,
    remediationCompleted,
    issuesInvalidated,
  ], () => {
    startPromise(reload());
  });
}

interface UseDataIssuesReloadReturn {
  loadedOnce: ComputedRef<boolean>;
  reloadAll: () => Promise<void>;
}

/**
 * Each surface needs its own list, summary and health reads after a processing pass.
 * A refresh started before completion cannot confirm the new results, even if it finishes later.
 */
export function useDataIssuesReload(
  refreshList: () => Promise<void>,
  refreshSummary: () => Promise<void>,
  refreshHealth: () => Promise<void>,
): UseDataIssuesReloadReturn {
  const processing = useHistoricalBalanceProcessingStore();
  const loadedPass = shallowRef<number>();
  const loadedOnce = computed<boolean>(() => get(loadedPass) === processing.historicalBalanceProcessingCompleted);

  async function reloadAll(): Promise<void> {
    const pass = processing.historicalBalanceProcessingCompleted;
    await Promise.all([refreshList(), refreshSummary(), refreshHealth()]);
    if (pass === processing.historicalBalanceProcessingCompleted)
      set(loadedPass, pass);
  }

  return { loadedOnce, reloadAll };
}
