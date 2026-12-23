import { createSharedComposable } from '@vueuse/core';
import { get } from '@vueuse/shared';
import { err, map as mapResult, ok, type Result } from 'plainfp/result';
import { useI18n } from 'vue-i18n';
import { msg } from '@/message-key';
import { logger } from '@/modules/core/common/logging/logging';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import { captureSession } from '@/modules/core/session/session-lifecycle';
import { Cancelled, combineSettled, onActionableError, type TaskError } from '@/modules/core/tasks/task-result';
import { useHistoryEventsApi } from '@/modules/history/api/events/use-history-events-api';
import { decodeActivity } from '@/modules/history/events/tx/decode.activity';
import { redecodeFlow } from '@/modules/history/events/tx/redecode.flow';
import { useUndecodedTransactionsStatus } from '@/modules/history/events/tx/use-undecoded-transactions-status';
import { useDecodingStatusStore } from '@/modules/history/use-decoding-status-store';
import { activityLabelFor } from '@/modules/task-center/activity-labels';
import { UMBRELLA_LANE } from '@/modules/task-center/core/orchestrator/spec';
import { type ActivityId, ActivityKind } from '@/modules/task-center/core/types';
import { useNativeTask } from '@/modules/task-center/use-native-task';

/**
 * Where a decode sits in a pre-declared tree: which syncs must finish before it may start, whose
 * child it is, and when it has nothing to do. Absent for the imperative re-decode entry points,
 * which submit a decode on its own and run it straight away.
 */
export interface DecodePlacement {
  readonly deps?: readonly ActivityId[];
  readonly parent?: ActivityId;
  readonly skipWhen?: () => boolean;
}

/**
 * Decoding a chain's transactions: the per-chain mechanism, and the flow that runs it over a set.
 *
 * Deliberately not everything decode-shaped. Re-decoding a *named* set of transactions or block
 * events lives in `useTargetedRedecode` (payload-specific, never rerunnable, pulls before
 * decoding), and the undecoded counts these consult live in `useUndecodedTransactionsStatus`.
 */
export const useHistoryTransactionDecoding = createSharedComposable(() => {
  const { t } = useI18n({ useScope: 'global' });

  const { decodeTransactions } = useHistoryEventsApi();
  const { cancelByKind, statusOf, submitTask } = useNativeTask();
  const { getUndecodedTransactionStatus, resetUndecodedTransactionsStatus } = useDecodingStatusStore();
  const { allTxChainsInfo, getChainName } = useSupportedChains();
  const { fetchUndecodedTransactionsBreakdown } = useUndecodedTransactionsStatus();

  /**
   * Submits the decoding activity for one chain.
   *
   * @remarks
   * The activity id is derived from the chain and the cache flag, so there is exactly one activity
   * per chain. That is what makes liveness, cancellation and rerun per-chain: decoding another
   * chain does not dedupe against this one, and cancelling this one leaves the others running.
   */
  const decodeTransactionsTask = async (
    chain: string,
    ignoreCache = false,
    placement: DecodePlacement = {},
  ): Promise<Result<void, TaskError>> => {
    const outcome = await submitTask({
      deps: placement.deps,
      id: decodeActivity.id({ chain, ignoreCache }),
      kind: decodeActivity.kind,
      lane: decodeActivity.laneOf?.({ chain, ignoreCache }),
      parent: placement.parent,
      rerunnable: true,
      run: async ({ runTask }): Promise<Result<void, TaskError>> => {
        if (placement.skipWhen?.())
          return ok(undefined);

        return mapResult(
          await runTask<boolean>(
            async () => decodeTransactions(chain, ignoreCache),
          ),
          () => {},
        );
      },
      subtitle: activityLabelFor(msg.$t('task_center.activity.tx_decoding.chain'), { chain: getChainName(chain) }),
      title: t('task_center.group.tx_decoding'),
    });

    onActionableError(outcome, error => logger.error(error.message));
    return outcome;
  };

  /**
   * A decode awaiting polling may have finished before the refetch inserted transactions.
   * Wait for that activity to settle so concurrent refetches can share a fresh pass.
   */
  async function decodeAfterRefetch(chain: string): Promise<Result<void, TaskError>> {
    if (statusOf(decodeActivity.kind, ...decodeActivity.partsOf({ chain, ignoreCache: false })).active) {
      const sameSession = captureSession();
      const previous = await decodeTransactionsTask(chain);
      if (!sameSession())
        return err(Cancelled({ message: 'session ended' }));
      if (!previous.ok)
        return previous;
    }
    return decodeTransactionsTask(chain);
  }

  /**
   * Decodes what is pending on every chain the backend reports undecoded transactions for.
   *
   * @remarks
   * Every chain with transactions decodes through the same endpoint, bitcoin chains included, so
   * the breakdown alone decides what runs. Unbounded on purpose: {@link DECODE_LANE} is what caps
   * how many chains decode at once.
   */
  const checkMissingEventsAndRedecode = async (): Promise<void> => {
    resetUndecodedTransactionsStatus();
    await fetchUndecodedTransactionsBreakdown();
    const chains = getUndecodedTransactionStatus()
      .filter(({ processed, total }) => processed < total)
      .map(({ chain }) => chain);
    await Promise.allSettled(chains.map(async chain => decodeTransactionsTask(chain)));
  };

  /**
   * The user-facing re-decode flow, as one activity with the per-chain decodes as its children. The
   * umbrella is what the task center names and what dedups re-entry; the chains are what actually
   * run, bounded by {@link DECODE_LANE}.
   *
   * This resolves the scope and then reads the shape off {@link redecodeFlow} rather than rebuilding
   * it, so what a test asserts about the declaration is what runs. The id carries the scope: a
   * scoped request identifying itself as the full run would be deduped onto a concurrent
   * redecode-all and silently handed that broader run's promise. A request naming every
   * chain *is* the full run, so it takes the canonical id and dedups deliberately.
   */
  const redecodeTransactions = async (chains: string[] = []): Promise<void> => {
    const allChains = get(allTxChainsInfo).map(chain => chain.id);
    const decodeChains = chains.length > 0 ? chains : allChains;
    const coversEverything = allChains.every(chain => decodeChains.includes(chain));
    const flowId = redecodeFlow.id(coversEverything ? undefined : decodeChains);
    const children = redecodeFlow.children(decodeChains);

    // The flow is submitted before its children, so its `run` awaits this rather than a still-empty array.
    let declared!: (work: readonly Promise<Result<void, TaskError>>[]) => void;
    const subtree = new Promise<readonly Promise<Result<void, TaskError>>[]>((resolve) => {
      declared = resolve;
    });

    const flow = submitTask({
      id: flowId,
      kind: redecodeFlow.kind,
      lane: UMBRELLA_LANE,
      rerunnable: false,
      resets: redecodeFlow.resets,
      userStarted: true,
      run: async (): Promise<Result<void, TaskError>> => combineSettled(await subtree),
      // Only the subtitle carries the scope, so a partial run does not read as the full one.
      subtitle: coversEverything
        ? undefined
        : activityLabelFor(msg.$t('task_center.activity.redecode.chains'), { chains: decodeChains.map(chain => getChainName(chain)).join(', ') }),
      title: t(redecodeFlow.titleKey),
    });

    declared(children.map(async child => decodeTransactionsTask(child.payload, true, { parent: flowId })));

    await flow;
  };

  /**
   * Cancels every decode in flight, whatever submitted it.
   *
   * @remarks
   * Decoding runs under two id shapes at once, `tx_decoding:&lt;chain&gt;` for a chain sweep and
   * `tx_decoding:&lt;chain&gt;:pull` for a targeted re-decode, so cancelling by id would leave the
   * other shape running.
   */
  function cancelDecoding(): void {
    cancelByKind(ActivityKind.TX_DECODING);
  }

  return {
    cancelDecoding,
    checkMissingEventsAndRedecode,
    decodeAfterRefetch,
    decodeTransactionsTask,
    // Re-exported because a decode is always preceded by a read of what is left to decode.
    fetchUndecodedTransactionsBreakdown,
    redecodeTransactions,
  };
});
