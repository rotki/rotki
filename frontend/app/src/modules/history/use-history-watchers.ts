import { startPromise } from '@shared/utils';
import { get } from '@vueuse/shared';
import { isEqual } from 'es-toolkit';
import { storeToRefs } from 'pinia';
import { watch } from 'vue';
import { useConnectedExchangesStore } from '@/modules/balances/exchanges/use-connected-exchanges-store';
import { watchDebounced } from '@/modules/core/common/async/scoped-timers';
import { logger } from '@/modules/core/common/logging/logging';
import { useRefWithDebounce } from '@/modules/core/common/use-ref-debounce';
import { hasLiveSession } from '@/modules/core/session/session-lifecycle';
import { useHistoricalBalances } from '@/modules/history/balances/use-historical-balances';
import { useHistoryEventsStatus } from '@/modules/history/events/use-history-events-status';
import { useUnmatchedAssetMovements } from '@/modules/history/events/use-unmatched-asset-movements';
import { useUnmatchedBridgeTransactions } from '@/modules/history/events/use-unmatched-bridge-transactions';
import { useHistoryDataFetching } from '@/modules/history/use-history-data-fetching';
import { useHistoryStore } from '@/modules/history/use-history-store';

const HISTORY_EVENTS_MODIFIED_DEBOUNCE_MS = 15_000;

async function runAutoMatchingStep(step: () => Promise<void>, failureMessage: string): Promise<void> {
  try {
    await step();
  }
  catch (error: unknown) {
    logger.error(failureMessage, error);
  }
}

/**
 * Reacts to history processing finishing: refreshes the status summary and runs the
 * post-processing steps.
 *
 * @remarks
 * Built by the session's monitor, so the watchers are disposed the moment the session ends, before
 * the store reset at logout ends processing: reacting to that would start post-processing for a
 * user who is gone, or leave `postProcessing` set in the state the next session starts from. The
 * debounced reprocessing still checks for a live session itself, since a debounced call already
 * pending runs after its watcher is disposed.
 */
export function useHistoryWatchers(): void {
  const { processing } = useHistoryEventsStatus();
  const { fetchTransactionStatusSummary } = useHistoryDataFetching();
  const historyStore = useHistoryStore();
  const { hasUnprocessedModifications } = storeToRefs(historyStore);
  const { triggerAssetMovementAutoMatching } = useUnmatchedAssetMovements();
  const { triggerBridgeAutoMatching } = useUnmatchedBridgeTransactions();
  const { triggerHistoricalBalancesProcessing } = useHistoricalBalances();
  const { connectedExchanges } = storeToRefs(useConnectedExchangesStore());

  const processingDebounced = useRefWithDebounce(processing, 500);

  // Debounced reprocessing after manual event modifications
  watchDebounced(
    () => historyStore.eventsVersion,
    () => {
      if (hasLiveSession() && get(hasUnprocessedModifications)) {
        historyStore.acknowledgeModifications();
        startPromise(triggerHistoricalBalancesProcessing());
      }
    },
    { debounce: HISTORY_EVENTS_MODIFIED_DEBOUNCE_MS },
  );

  watch(
    [processing, connectedExchanges],
    async (
      [currentProcessing, connectedExchanges],
      [previousProcessing, previousConnectedExchanges],
    ) => {
      if (
        currentProcessing !== previousProcessing ||
        !isEqual(connectedExchanges, previousConnectedExchanges)
      ) {
        await fetchTransactionStatusSummary();
      }
    },
  );

  watch(processing, (isProcessing, wasProcessing) => {
    if (!isProcessing && wasProcessing)
      historyStore.setPostProcessing(true);
  });

  watch(processingDebounced, async (processing, wasProcessing) => {
    if (!processing && wasProcessing) {
      try {
        await runAutoMatchingStep(
          triggerAssetMovementAutoMatching,
          'Failed to run asset movement auto-matching:',
        );
        await runAutoMatchingStep(
          triggerBridgeAutoMatching,
          'Failed to run bridge auto-matching:',
        );
        historyStore.acknowledgeModifications();
        await triggerHistoricalBalancesProcessing();
      }
      finally {
        historyStore.setPostProcessing(false);
      }
    }
  });
}
