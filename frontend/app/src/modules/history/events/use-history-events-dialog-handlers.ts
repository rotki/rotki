import type { Exchange } from '@/modules/balances/types/exchanges';
import type { DialogEventHandlers } from '@/modules/history/events/dialog-types';
import type { LocationAndTxRef, PullLocationTransactionPayload } from '@/modules/history/events/event-payloads';
import type { RefreshTransactionsParams } from '@/modules/history/events/tx/types';
import type { RepullingTransactionResult } from '@/modules/history/events/tx/use-history-transactions';
import { type NotificationAction, NotificationKind, Severity } from '@rotki/common';
import { useI18n } from 'vue-i18n';
import { useRouter } from 'vue-router';
import { useNotifications } from '@/modules/core/notifications/use-notifications';

interface UseHistoryEventsDialogHandlersDeps {
  /** Fetches event data and refreshes associated locations/labels. */
  fetchDataAndLocations: () => Promise<void>;
  /** Forces EVM transaction redecoding for the given payload. */
  forceRedecodeEvmEvents: (data: PullLocationTransactionPayload) => Promise<void>;
  /** Refreshes transactions with the given parameters. */
  refreshTransactions: (params?: RefreshTransactionsParams) => Promise<void>;
  /** Checks for missing events and redecodes them. */
  checkMissingEventsAndRedecode: () => Promise<void>;
}

export function useHistoryEventsDialogHandlers(deps: UseHistoryEventsDialogHandlersDeps): DialogEventHandlers {
  const { checkMissingEventsAndRedecode, fetchDataAndLocations, forceRedecodeEvmEvents, refreshTransactions } = deps;

  const { t } = useI18n({ useScope: 'global' });
  const router = useRouter();
  const { notify } = useNotifications();

  const handleTransactionRedecode = async (txRef: LocationAndTxRef): Promise<void> => {
    await forceRedecodeEvmEvents({ transactions: [txRef] });
  };

  function transactionAction({ newTransactions, newTransactionsCount }: RepullingTransactionResult): NotificationAction | undefined {
    if (newTransactionsCount === 0)
      return undefined;

    return {
      action: async (): Promise<void> => {
        await router.push({
          name: '/history/events/',
          query: { txRefs: Object.values(newTransactions).flat() },
        });
      },
      label: t('actions.repulling_transaction.success.action'),
    };
  }

  return {
    onHistoryEventSaved: fetchDataAndLocations,
    onRedecodeTransaction: handleTransactionRedecode,
    onRepullExchangeEvents: async (exchanges: Exchange[]): Promise<void> => {
      await refreshTransactions({
        disableEvmEvents: true,
        payload: {
          exchanges,
        },
        userInitiated: true,
      });
    },
    onRepullTransactions: async (result: RepullingTransactionResult): Promise<void> => {
      if (!result.decoding)
        await checkMissingEventsAndRedecode();

      const { newHistoryEventsCount, newTransactionsCount } = result;

      // Hyperliquid core events have no tx hash, so they are only reported through the events count.
      const messages: string[] = [];
      if (newTransactionsCount > 0)
        messages.push(t('actions.repulling_transaction.success.description', { length: newTransactionsCount }, newTransactionsCount));
      if (newHistoryEventsCount > 0)
        messages.push(t('actions.repulling_transaction.success.events_description', { length: newHistoryEventsCount }, newHistoryEventsCount));

      if (result.decoding === 'pending')
        messages.push(t('actions.repulling_transaction.pending'));
      else if (result.decoding === 'unverified')
        messages.push(t('actions.repulling_transaction.unverified'));
      else if (result.needsDecoding)
        messages.push(t('actions.repulling_transaction.success.decoded'));

      notify({
        action: transactionAction(result),
        message: messages.length > 0 ? messages.join('\n') : t('actions.repulling_transaction.success.no_tx_description'),
        kind: NotificationKind.RESULT,
        severity: result.decoding === 'pending' || result.decoding === 'unverified' ? Severity.WARNING : Severity.INFO,
        title: t('actions.repulling_transaction.task.title'),
      });
    },
    onTransactionAdded: handleTransactionRedecode,
  };
}
