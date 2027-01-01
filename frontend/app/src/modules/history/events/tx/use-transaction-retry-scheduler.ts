import type { ChainAddress } from '@/modules/history/events/event-payloads';
import { startPromise } from '@shared/utils';
import { get } from '@vueuse/shared';
import { computed, onScopeDispose, onWatcherCleanup, watch, watchEffect } from 'vue';
import { useAccountLoadState } from '@/modules/accounts/use-account-load-state';
import { decodeActivity } from '@/modules/history/events/tx/decode.activity';
import { accountSyncActivity, historySyncActivity } from '@/modules/history/events/tx/sync.activity';
import { useHistoryTransactionAccounts } from '@/modules/history/events/tx/use-history-transaction-accounts';
import { useRefreshTransactions } from '@/modules/history/events/tx/use-refresh-transactions';
import { type TransactionRetry, useTransactionRetries } from '@/modules/history/events/tx/use-transaction-retries';
import { Purgeable } from '@/modules/session/purge';
import { purgeActivity } from '@/modules/session/session.activity';
import { type ActivityId, ActivityStatus } from '@/modules/task-center/core/types';
import { useTaskOrchestrator } from '@/modules/task-center/use-task-orchestrator';

/** Owned by the session monitor. Waiting occupies no scheduler slots and survives page changes. */
export function useTransactionRetryScheduler(): void {
  const { activities, statusOf, useIsActive, useIsActivePrefix } = useTaskOrchestrator();
  const { ready } = useAccountLoadState();
  const { getEvmAccounts } = useHistoryTransactionAccounts();
  const { retryTransactions } = useRefreshTransactions();
  const { cancel, clear, pending } = useTransactionRetries();
  const refreshing = useIsActive(historySyncActivity.kind);
  const decoding = useIsActive(decodeActivity.kind);
  const purging = useIsActivePrefix(purgeActivity.kind, Purgeable.TRANSACTIONS);

  const enabled = computed<Set<ActivityId>>(() => new Set(getEvmAccounts().map(account => accountSyncActivity.id(account))));

  /** A later purge deliberately removed the history this retry would fetch. */
  function purgedSince({ account, settledAt }: TransactionRetry): boolean {
    return ['', account.chain].some((value) => {
      const parts = purgeActivity.partsOf({ purgeable: Purgeable.TRANSACTIONS, value });
      const { lastCompletedAt } = statusOf(purgeActivity.kind, ...parts);
      return lastCompletedAt !== undefined && lastCompletedAt >= settledAt;
    });
  }

  /** A manual rerun replaces the failed row even when it fails again under the same id. */
  watchEffect(() => {
    if (pending.size === 0 || !get(ready))
      return;

    const stale = new Set(pending.keys());
    for (const { id, status, settledAt } of get(activities)) {
      if (status !== ActivityStatus.FAILED)
        continue;

      const retry = pending.get(id);
      if (retry && retry.settledAt === settledAt && get(enabled).has(id) && !purgedSince(retry))
        stale.delete(id);
    }
    for (const id of stale)
      cancel(id);
  });

  const next = computed<TransactionRetry | undefined>(() => {
    if (pending.size === 0 || get(refreshing) || get(decoding) || get(purging) || !get(ready))
      return undefined;

    let first: TransactionRetry | undefined;
    for (const retry of pending.values()) {
      if (!first || retry.due < first.due)
        first = retry;
    }
    return first;
  });

  function retryDue(first: TransactionRetry): void {
    const through = Math.max(first.due, Date.now());
    const accounts: ChainAddress[] = [];
    for (const [id, retry] of pending) {
      if (retry.due <= through && retry.attempt === first.attempt) {
        cancel(id);
        accounts.push(retry.account);
      }
    }
    if (accounts.length > 0)
      startPromise(retryTransactions(accounts, first.attempt));
  }

  watch(next, (retry) => {
    if (!retry)
      return;

    const timer = setTimeout(retryDue, Math.max(0, retry.due - Date.now()), retry);
    onWatcherCleanup(() => clearTimeout(timer));
  }, { immediate: true });

  onScopeDispose(clear);
}
