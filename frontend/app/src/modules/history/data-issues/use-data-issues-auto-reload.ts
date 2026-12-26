import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, onScopeDispose, type Ref, shallowRef, watch } from 'vue';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';
import { useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';
import { useSyncCompleted } from '@/modules/shell/sync-progress/use-sync-completed';

/**
 * Balance progress is live only. Release the automatic check on disconnect and refresh
 * the saved evidence once on reconnect. Manual requests keep their own running state.
 */
export function useBalanceInvestigationRecovery(connected: Readonly<Ref<boolean>>): void {
  const remediation = useDataIssueRemediationStore();
  let interrupted = false;

  watch(connected, (online) => {
    if (!online && remediation.investigating !== undefined) {
      remediation.setInvestigation();
      interrupted = true;
    }
    else if (online && interrupted) {
      interrupted = false;
      remediation.notifyInvestigationsCompleted();
    }
  }, { flush: 'sync' });
}

/**
 * Reloads the issues when something that changes them has finished.
 *
 * @remarks
 * A finished sync, a finished historical balance processing and a finished current balance
 * detection are what detect new issues; a finished auto-remediation run resolves or re-states
 * them; and external mutations such as marking tokens as spam remove their persisted issues.
 *
 * @param reload - refresh the surface after a change to issues or history
 * @param refreshList - read new investigation evidence on surfaces that show it
 */
export function useDataIssuesAutoReload(
  reload: () => Promise<void>,
  refreshList?: () => Promise<void>,
): void {
  const {
    currentBalanceDetectionCompleted,
    historicalBalanceProcessingCompleted,
    historicalBalanceProcessingFailed,
  } = storeToRefs(useHistoricalBalanceProcessingStore());
  const { investigationsCompleted, remediationCompleted } = storeToRefs(useDataIssueRemediationStore());
  const inboxStore = useDataIssuesInboxStore();
  const { issuesInvalidated } = storeToRefs(inboxStore);
  const { syncCompleted } = useSyncCompleted();

  inboxStore.incrementReloadListeners();
  onScopeDispose(() => inboxStore.decrementReloadListeners());

  if (refreshList)
    watch(investigationsCompleted, () => startPromise(refreshList()));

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
