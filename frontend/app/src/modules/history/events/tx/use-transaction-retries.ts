import type { ChainAddress } from '@/modules/history/events/event-payloads';
import { createSharedComposable } from '@vueuse/core';
import { get } from '@vueuse/shared';
import { shallowReactive } from 'vue';
import { FailureCause } from '@/modules/core/api/failure-cause';
import { accountSyncActivity } from '@/modules/history/events/tx/sync.activity';
import { type ActivityId, ActivityStatus } from '@/modules/task-center/core/types';
import { useTaskOrchestrator } from '@/modules/task-center/use-task-orchestrator';

const DELAYS = [10 * 60_000, 30 * 60_000];

export interface TransactionRetry {
  readonly account: ChainAddress;
  readonly attempt: number;
  readonly due: number;
  readonly settledAt: number;
}

interface TransactionRetries {
  pending: ReadonlyMap<ActivityId, TransactionRetry>;
  cancel: (id: ActivityId) => void;
  schedule: (accounts: ChainAddress[], attempt: number) => void;
  clear: () => void;
}

/** One deadline per refresh so accounts on the same chain share a single decode pass. */
export const useTransactionRetries = createSharedComposable((): TransactionRetries => {
  const { activities } = useTaskOrchestrator();
  const pending = shallowReactive(new Map<ActivityId, TransactionRetry>());

  function schedule(accounts: ChainAddress[], attempt: number): void {
    const delay = DELAYS[attempt - 1];
    if (delay === undefined || accounts.length === 0)
      return;

    const due = Date.now() + delay + Math.floor(Math.random() * 30_000);
    const byId = new Map(get(activities).map(activity => [activity.id, activity]));
    for (const account of accounts) {
      const id = accountSyncActivity.id(account);
      const activity = byId.get(id);
      if (activity?.status === ActivityStatus.FAILED && activity.settledAt !== undefined
        && (activity.failureCause === FailureCause.NETWORK || activity.failureCause === FailureCause.RATE_LIMITED)) {
        pending.set(id, { account, attempt, due, settledAt: activity.settledAt });
      }
    }
  }

  return {
    cancel: id => pending.delete(id),
    clear: () => pending.clear(),
    pending,
    schedule,
  };
});
