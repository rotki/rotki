import type { ReconciliationResponse } from '@/modules/history/reconciliation/schemas';
import { until } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, onScopeDispose, type Ref, shallowRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { RefreshMode } from '@/modules/balances/types/refresh-mode';
import { useBlockchainBalances } from '@/modules/balances/use-blockchain-balances';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { captureSession } from '@/modules/core/session/session-lifecycle';
import { combineSettled, isActionable, isCancellation } from '@/modules/core/tasks/task-result';
import { useHistoricalBalances } from '@/modules/history/balances/use-historical-balances';
import { useDataIssuesDetection } from '@/modules/history/data-issues/use-data-issues-detection';
import { useHistoryTransactionAccounts } from '@/modules/history/events/tx/use-history-transaction-accounts';
import { useHistoryTransactionDecoding } from '@/modules/history/events/tx/use-history-transaction-decoding';
import { useRefreshTransactions } from '@/modules/history/events/tx/use-refresh-transactions';

const recoveryOrder = ['decode', 'sync', 'refresh', 'process'] as const;

type Recovery = typeof recoveryOrder[number];

/** Cycle through remaining actions so one missing receipt cannot starve the other steps. */
function recoveryFor(report: ReconciliationResponse | undefined, previous: Recovery | undefined): Recovery | undefined {
  if (!report)
    return undefined;
  const targets = report.recovery ?? [];
  const needed = {
    decode: targets.some(target => target.decode),
    sync: report.pendingReasons?.includes('history_not_synced'),
    refresh: targets.some(target => target.refresh),
    process: report.checkBlocker && report.checkBlocker !== 'busy',
  };
  const start = previous ? recoveryOrder.indexOf(previous) + 1 : 0;
  return [...recoveryOrder.slice(start), ...recoveryOrder.slice(0, start)].find(action => needed[action]);
}

interface CheckControls {
  checkLabel: ComputedRef<string>;
  checkNow: () => Promise<void>;
  detecting: ComputedRef<boolean>;
}

export function useReconciliationCheck(
  summary: Readonly<Ref<ReconciliationResponse | undefined>>,
  refresh: () => Promise<void>,
  failure: Readonly<Ref<unknown>>,
  checkError: Ref<string | undefined>,
  checkNotice: Ref<string | undefined>,
): CheckControls {
  const { t } = useI18n({ useScope: 'global' });
  const preparing = shallowRef<boolean>(false);
  const disposed = shallowRef<boolean>(false);
  onScopeDispose(() => set(disposed, true));
  const { detect, detecting } = useDataIssuesDetection(refresh);
  const { getAllAccounts } = useHistoryTransactionAccounts();
  const { refreshTransactions } = useRefreshTransactions();
  const { decodeTransactionsTask } = useHistoryTransactionDecoding();
  const { refreshBlockchainBalances } = useBlockchainBalances();
  const { triggerHistoricalBalancesProcessing } = useHistoricalBalances();
  const previous = shallowRef<Recovery>();
  const recovery = computed<Recovery | undefined>(() => recoveryFor(get(summary), get(previous)));
  const checkLabel = computed<string>(() => {
    switch (get(recovery)) {
      case 'decode': return t('data_issues.reconciliation.check.decode');
      case 'sync': return t('data_issues.reconciliation.check.sync');
      case 'refresh': return t('data_issues.reconciliation.check.refresh');
      case 'process': return t('data_issues.reconciliation.check.process');
      case undefined: return t('data_issues.reconciliation.check.action');
    }
  });

  function addError(message?: string): void {
    if (message)
      set(checkError, [get(checkError), message].filter(Boolean).join(' '));
  }

  /** Processing is scheduled asynchronously. Completion messages refresh the report. */
  async function waitForIdle(active: () => boolean): Promise<boolean> {
    await refresh();
    while (active() && get(summary)?.checkBlocker === 'busy' && get(failure) === undefined) {
      await until(() => get(disposed) || get(failure) !== undefined || get(summary)?.checkBlocker !== 'busy')
        .toBe(true, { timeout: 60000 });
      if (active() && get(summary)?.checkBlocker === 'busy')
        await refresh();
    }
    return active() && get(failure) === undefined;
  }

  async function recover(action: Exclude<Recovery, 'process'>, active: () => boolean): Promise<boolean> {
    if (action === 'decode') {
      const targets = get(summary)?.recovery ?? [];
      const result = await combineSettled(targets
        .filter(target => target.decode)
        .map(async target => decodeTransactionsTask(target.chain)));
      if (!result.ok && isActionable(result.error))
        addError(result.error.message);
      return result.ok || !isCancellation(result.error);
    }
    if (action === 'sync') {
      await refreshTransactions({ userInitiated: true });
      return true;
    }

    return refreshAndSync(active);
  }

  /** Chain-wide balance queries advance observations for every wallet, including native balances. */
  async function refreshAndSync(active: () => boolean): Promise<boolean> {
    const chains = get(summary)?.recovery?.filter(target => target.refresh) ?? [];
    const results = await Promise.allSettled(chains.map(async ({ chain, detectAddresses }) => {
      if (detectAddresses.length > 0)
        await refreshBlockchainBalances({ blockchain: chain }, RefreshMode.USER, { detect: true, detectAddresses });
      else
        await refreshBlockchainBalances({ blockchain: chain }, RefreshMode.USER);
    }));
    if (!active())
      return false;
    const refreshed = chains.filter((_, index) => results[index].status === 'fulfilled');
    const failed = results.find(result => result.status === 'rejected');
    if (failed) {
      if (isRequestCancellation(failed.reason))
        return false;
      addError(getErrorMessage(failed.reason));
    }
    if (refreshed.length === 0)
      return true;

    const accounts = getAllAccounts(refreshed.map(target => target.chain));
    if (accounts.length > 0)
      await refreshTransactions({ payload: { accounts }, userInitiated: true });
    return true;
  }

  async function prepare(action: Recovery): Promise<boolean> {
    const sameSession = captureSession();
    const active = (): boolean => !get(disposed) && sameSession();
    if (action !== 'process') {
      try {
        if (!await recover(action, active))
          return false;
      }
      catch (error: unknown) {
        if (isRequestCancellation(error))
          return false;
        addError(getErrorMessage(error));
      }
      if (!active() || !await waitForIdle(active))
        return false;
    }
    set(previous, action);
    if (!get(summary)?.checkBlocker)
      return true;
    return processHistory(active);
  }

  async function processHistory(active: () => boolean): Promise<boolean> {
    if (!await triggerHistoricalBalancesProcessing()) {
      addError(t('data_issues.processing.not_started'));
      return false;
    }
    return active() && await waitForIdle(active) && get(summary)?.checkBlocker === null;
  }

  async function compare(): Promise<void> {
    const result = await detect();
    if (!result.success) {
      addError(result.message);
      if (result.conflict)
        await refresh();
      return;
    }
    if (result.cancelled || get(failure) !== undefined || result.compared === undefined)
      return;
    const waiting = get(summary)?.totals.pending ?? 0;
    if (result.compared > 0)
      set(checkNotice, t('data_issues.reconciliation.check.compared', { count: result.compared }, result.compared));
    else if (waiting > 0)
      set(checkNotice, t('data_issues.reconciliation.check.no_balances_compared', { count: waiting }, waiting));
  }

  async function checkNow(): Promise<void> {
    if (get(preparing) || get(detecting) || get(summary)?.checkBlocker === 'busy')
      return;
    set(checkError, undefined);
    set(checkNotice, undefined);
    set(preparing, true);
    try {
      const action = get(recovery);
      if (action && !await prepare(action))
        return;
      await compare();
    }
    catch (error: unknown) {
      addError(getErrorMessage(error));
    }
    finally {
      set(preparing, false);
    }
  }

  return { checkLabel, checkNow, detecting: computed<boolean>(() => get(preparing) || get(detecting)) };
}
