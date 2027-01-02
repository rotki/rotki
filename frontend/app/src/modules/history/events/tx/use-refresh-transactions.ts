import type { RefreshTransactionsParams } from './types';
import { startPromise } from '@shared/utils';
import { err, type Result } from 'plainfp/result';
import { onScopeDispose } from 'vue';
import { useI18n } from 'vue-i18n';
import { useAccountLoadState } from '@/modules/accounts/use-account-load-state';
import { logger } from '@/modules/core/common/logging/logging';
import { sigilBus } from '@/modules/core/sigil/event-bus';
import { combineOutcomes, type TaskError, TaskFailed } from '@/modules/core/tasks/task-result';
import { OnlineHistoryEventsQueryType } from '@/modules/history/events/schemas';
import { historySyncFlow } from '@/modules/history/events/tx/history-sync.flow';
import { historySyncActivity } from '@/modules/history/events/tx/sync.activity';
import { HISTORY_STALE_AFTER, type RefreshTargets, useHistoryRefreshPolicy } from '@/modules/history/events/tx/use-history-refresh-policy';
import { useRefreshHandlers } from '@/modules/history/events/tx/use-refresh-handlers';
import { useTransactionRetries } from '@/modules/history/events/tx/use-transaction-retries';
import { useTransactionSync } from '@/modules/history/events/tx/use-transaction-sync';
import { UNDECODED_BREAKDOWN_ID, useUndecodedTransactionsStatus } from '@/modules/history/events/tx/use-undecoded-transactions-status';
import { useDecodingStatusStore } from '@/modules/history/use-decoding-status-store';
import { useSchedulerState } from '@/modules/session/use-scheduler-state';
import { type ActivityId, useNativeTask } from '@/modules/task-center/use-native-task';

interface RetryBatch {
  accounts: RefreshTargets['accounts'];
  attempt: number;
  canSync: (id: ActivityId) => boolean;
}

type RefreshPlan = RefreshTargets & { retry?: RetryBatch };

interface UseRefreshTransactionsReturn {
  refreshTransactions: (params?: RefreshTransactionsParams) => Promise<void>;
  retryTransactions: (retry: RetryBatch) => Promise<void>;
}

/**
 * Which wave of a sync a run is. `CONTINUATION` is the drained follow-up: it belongs to the sync
 * already on screen, so it adds to that progress rather than starting its own, and it does not
 * drain again (see {@link drainPending} for why one wave per run is the bound).
 */
const RefreshWave = {
  CONTINUATION: 'continuation',
  INITIAL: 'initial',
} as const;

type RefreshWave = (typeof RefreshWave)[keyof typeof RefreshWave];

interface PlannedOperation {
  accounts: boolean;
  work: Promise<Result<void, TaskError>[]>;
}

/** The lane the history sync umbrella runs on, resolved once from its descriptor. */
const HISTORY_SYNC_LANE = historySyncActivity.laneOf?.();

export function useRefreshTransactions(): UseRefreshTransactionsReturn {
  let timeout: NodeJS.Timeout;

  const { statusOf, submitTask } = useNativeTask();
  const { fetchUndecodedTransactionsBreakdown } = useUndecodedTransactionsStatus();
  const { resetUndecodedTransactionsStatus } = useDecodingStatusStore();

  const { schedule } = useTransactionRetries();
  const { syncTransactionsByChains } = useTransactionSync();
  const {
    detectNovelty,
    filterSyncingBanks,
    filterSyncingExchanges,
    resolveInputAccounts,
    resolveRefreshTargets,
    shouldNotRefresh,
  } = useHistoryRefreshPolicy();
  const { pending: accountsPending } = useAccountLoadState();
  const { queryAllBankEvents, queryAllExchangeEvents, queryOnlineEvent } = useRefreshHandlers();
  const { onHistoryFinished, onHistoryStarted } = useSchedulerState();
  const { t } = useI18n({ useScope: 'global' });

  /**
   * A continuation carries only what the previous wave did not know about, so everything here that
   * clears state has to be skipped for it: the first wave's undecoded counts belong to the same
   * sync, and wiping them would restart what that wave already reported.
   */
  function initializeRefresh(targets: RefreshTargets, wave: RefreshWave): void {
    const continuation = wave === RefreshWave.CONTINUATION;

    if (!(targets.accounts.length > 0 || targets.exchanges.length > 0 || targets.banks.length > 0)) {
      return;
    }

    onHistoryStarted();

    if (!continuation && targets.accounts.length > 0 && targets.shouldShowSyncProgress)
      resetUndecodedTransactionsStatus();
  }

  function resolveOnlineQueries(
    targets: RefreshTargets,
    disableEvmEvents: boolean,
    queries: OnlineHistoryEventsQueryType[] | undefined,
  ): OnlineHistoryEventsQueryType[] {
    if (targets.fullRefresh || disableEvmEvents)
      return [OnlineHistoryEventsQueryType.ETH_WITHDRAWALS, OnlineHistoryEventsQueryType.BLOCK_PRODUCTIONS];
    return queries ?? [];
  }

  /**
   * The work of one wave, one entry per batch: accounts, exchanges and banks each dispatch as one
   * batch (see {@link executeOperations}), online queries one each. `accounts` marks the half that
   * carries the umbrella's verdict.
   */
  function planOperations(
    targets: RefreshPlan,
    children: ReturnType<typeof historySyncFlow.children>,
    umbrella: ActivityId,
    decodeAfter: readonly ActivityId[],
  ): PlannedOperation[] {
    const exchanges = children.flatMap(child => child.payload.type === 'exchange' ? [child.payload.exchange] : []);
    const banks = children.flatMap(child => child.payload.type === 'bank' ? [child.payload.bank] : []);

    return [
      ...(targets.accounts.length > 0
        ? [{ accounts: true, work: syncTransactionsByChains(targets.accounts, umbrella, decodeAfter, targets.retry?.canSync) }]
        : []),
      ...(exchanges.length > 0 ? [{ accounts: false, work: queryAllExchangeEvents(exchanges, umbrella) }] : []),
      ...(banks.length > 0 ? [{ accounts: false, work: queryAllBankEvents(banks, umbrella) }] : []),
      ...children.flatMap(child => child.payload.type === 'online'
        ? [{ accounts: false, work: queryOnlineEvent(child.payload.query, umbrella).then(outcome => [outcome]) }]
        : []),
    ];
  }

  /**
   * Dispatches every half of a refresh (chains, exchanges and online queries) and reduces them to
   * the umbrella's single verdict.
   *
   * @remarks
   * Chains and exchanges dispatch as a batch rather than per declared child, because each owns a
   * fan-out shape the declaration cannot express: chains group accounts onto per-chain lanes then
   * hand off to a decode, exchanges run one location's accounts in sequence. Driving those per child
   * silently discards both. The declaration still names every child with the same id constructors
   * the producers submit under, so the tree and progress stay accurate.
   *
   * The undecoded count is fetched under the umbrella in the same tick as the children rather than
   * awaited before them, so the whole subtree exists from the start and a cancel of the umbrella
   * reaches all of it. Each decode waits for the count through `deps`, since the count is what its
   * progress starts from; the syncs do not need it and start at once.
   *
   * @returns the **account half's** verdict alone. Nothing else may vote: fold all three kinds
   * together and a protocol query that happened to succeed records the completion over a run where
   * every chain failed. Nor may it require every kind to succeed: an online source failing is
   * ordinary, a missing key or an unauthenticated integration, and failing the umbrella on that
   * re-syncs history forever. The entry answers one question, "has the account history loaded".
   */
  async function executeOperations(
    targets: RefreshPlan,
    disableEvmEvents: boolean,
    queries: OnlineHistoryEventsQueryType[] | undefined,
    umbrella: ActivityId,
  ): Promise<Result<void, TaskError>> {
    const breakdown = targets.fullRefresh || targets.decodableAccounts.length > 0
      ? fetchUndecodedTransactionsBreakdown(umbrella)
      : undefined;

    const asyncOperations = planOperations(targets, historySyncFlow.children({
      accounts: targets.accounts,
      banks: targets.queryBanks ? targets.usedBanks : [],
      exchanges: targets.queryExchanges ? targets.usedExchanges : [],
      queries: resolveOnlineQueries(targets, disableEvmEvents, queries),
    }), umbrella, breakdown ? [UNDECODED_BREAKDOWN_ID] : []);

    const accountOutcomes: Result<void, TaskError>[] = [];
    const otherOutcomes: Result<void, TaskError>[] = [];

    for (const operation of asyncOperations) {
      const sink = operation.accounts ? accountOutcomes : otherOutcomes;
      try {
        sink.push(...await operation.work);
      }
      catch (error: unknown) {
        logger.error(error);
        sink.push(err(TaskFailed({ cause: error, message: 'a refresh operation threw' })));
      }
    }

    await breakdown;
    startPromise(fetchUndecodedTransactionsBreakdown());

    return accountOutcomes.length > 0
      ? combineOutcomes(accountOutcomes)
      : combineOutcomes(otherOutcomes);
  }

  /**
   * Pick up whatever was added while this refresh was running.
   *
   * An account added mid-refresh has never been attempted, which is what the completion ledger
   * answers, so the drain is the same novelty question asked again once the umbrella settles.
   *
   * Three things it must keep doing:
   * - Pass the novel items as an explicit payload. A full refresh escalates novelty into
   *   `getAllAccounts` and would re-sync every account instead of the few that arrived late.
   * - Keep the delay. `submitTask` resolves a tick before the record settles, so immediate re-entry
   *   reads the umbrella as active and takes the early return, dropping the drain.
   * - Drain once per run. The ledger is a *derived* question, so an account that never gets a
   *   `TX_SYNC` activity reads as novel forever and would re-trigger every 100ms.
   */
  function drainPending(params: RefreshTransactionsParams): void {
    const { chains = [] } = params;
    const accounts = resolveInputAccounts(undefined, true, chains);
    const { newAccounts, newBanks, newExchanges } = detectNovelty(accounts, filterSyncingExchanges(undefined), filterSyncingBanks(undefined));

    if (newAccounts.length === 0 && newExchanges.length === 0 && newBanks.length === 0)
      return;

    timeout = setTimeout(() => {
      startPromise(refreshOnce({
        ...params,
        payload: {
          ...params.payload,
          accounts: newAccounts.length > 0 ? newAccounts : undefined,
          banks: newBanks.length > 0 ? newBanks : undefined,
          exchanges: newExchanges.length > 0 ? newExchanges : undefined,
        },
      }, RefreshWave.CONTINUATION));
    }, 100);
  }

  /**
   * One wave of a refresh, as a single HISTORY_SYNC umbrella parenting every chain, exchange and
   * decode it fans out into.
   *
   * @remarks
   * The umbrella's liveness is the re-entrancy guard and its freshness answers "has history ever
   * loaded", which is why it takes its outcome from the children rather than returning a foregone
   * `ok`.
   *
   * An unconditional success lets an all-failed first sync record "history has loaded", and every
   * later refresh then short-circuits on it. For the same reason it cannot be a `container`: the
   * ledger entry is needed, it just has to be true. A run that targeted nothing settles SKIPPED,
   * which stops a refresh fired before any account loaded from claiming the whole history.
   *
   * The liveness check has to stay outside the activity: `submitTask` dedups by id, so a caller
   * that tests it from inside `run` is handed the in-flight promise and the branch never executes.
   */
  async function refreshOnce(params: RefreshTransactionsParams, wave: RefreshWave): Promise<void> {
    const { chains = [], payload = {}, userInitiated = false } = params;
    const fullRefresh = Object.keys(payload).length === 0;

    const accountRead = accountsPending();
    if (accountRead)
      await accountRead;

    const usedExchanges = filterSyncingExchanges(payload.exchanges);
    const usedBanks = filterSyncingBanks(payload.banks);
    const allCurrentAccounts = resolveInputAccounts(payload.accounts, fullRefresh, chains);
    const novelty = detectNovelty(allCurrentAccounts, usedExchanges, usedBanks);

    const status = statusOf(historySyncActivity.kind);
    if (shouldNotRefresh({ alreadyLoaded: status.everCompleted && !userInitiated, novelty }))
      return;

    if (status.active)
      return;

    const targets = resolveRefreshTargets(payload, novelty, {
      chains,
      everRefreshed: status.everCompleted,
      fullRefresh,
      inputAccounts: allCurrentAccounts,
      usedBanks,
      usedExchanges,
      userInitiated,
    });

    await submitRefresh(targets, wave, params);
    if (wave === RefreshWave.INITIAL)
      drainPending(params);
  }

  /**
   * A recovery shares the refresh lock but runs as a container. Its success cannot restore
   * global freshness after a purge of history outside the retry batch.
   */
  async function retryTransactions(retry: RetryBatch): Promise<void> {
    await submitRefresh({
      accounts: retry.accounts,
      banks: [],
      decodableAccounts: retry.accounts,
      exchanges: [],
      fullRefresh: false,
      queryBanks: false,
      queryExchanges: false,
      retry,
      shouldShowSyncProgress: false,
      usedBanks: [],
      usedExchanges: [],
    }, RefreshWave.CONTINUATION, {});
  }

  async function submitRefresh(
    targets: RefreshPlan,
    wave: RefreshWave,
    { userInitiated = false, disableEvmEvents = false, payload }: RefreshTransactionsParams,
  ): Promise<void> {
    const umbrellaId = historySyncActivity.id();

    await submitTask({
      container: !!targets.retry,
      id: umbrellaId,
      kind: historySyncActivity.kind,
      lane: HISTORY_SYNC_LANE,
      rerunnable: false,
      staleAfter: HISTORY_STALE_AFTER,
      userStarted: userInitiated,
      run: async ({ cancelled }): Promise<Result<void, TaskError>> => {
        initializeRefresh(targets, wave);

        try {
          const outcome = await executeOperations(targets, disableEvmEvents, payload?.queries, umbrellaId);
          if (!cancelled())
            schedule(targets.accounts, (targets.retry?.attempt ?? 0) + 1);
          return outcome;
        }
        catch (error) {
          logger.error(error);
          return err(TaskFailed({ cause: error, message: 'the history refresh threw' }));
        }
        finally {
          onHistoryFinished();
          sigilBus.emit('history:ready');
        }
      },
      title: t('task_center.group.history_sync'),
    });
  }

  async function refreshTransactions(params: RefreshTransactionsParams = {}): Promise<void> {
    await refreshOnce(params, RefreshWave.INITIAL);
  }

  onScopeDispose(() => {
    if (timeout)
      clearTimeout(timeout);
  });

  return {
    refreshTransactions,
    retryTransactions,
  };
}
