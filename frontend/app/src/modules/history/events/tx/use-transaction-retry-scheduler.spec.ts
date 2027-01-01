import type { useHistoryEventsApi } from '@/modules/history/api/events/use-history-events-api';
import { withSetup } from '@test/utils/with-setup';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { ok, type Result } from 'plainfp/result';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { ref } from 'vue';
import { FailureCause } from '@/modules/core/api/failure-cause';
import { IncompleteQueryError } from '@/modules/core/api/types/errors';
import { type ChainAddress, TransactionChainType } from '@/modules/history/events/event-payloads';
import { Purgeable } from '@/modules/session/purge';
import { purgeActivity } from '@/modules/session/session.activity';
import { ActivityStatus } from '@/modules/task-center/core/types';
import { useTaskOrchestrator } from '@/modules/task-center/use-task-orchestrator';
import { accountSyncActivity, historySyncActivity } from './sync.activity';
import { useRefreshTransactions } from './use-refresh-transactions';
import { useTransactionRetries } from './use-transaction-retries';
import { useTransactionRetryScheduler } from './use-transaction-retry-scheduler';

const accounts = ref<ChainAddress[]>([]);
const failures = new Map<string, FailureCause>();

type Api = ReturnType<typeof useHistoryEventsApi>;

const fetchTransactionsTask = vi.fn<Api['fetchTransactionsTask']>();
const decodeTransactions = vi.fn<Api['decodeTransactions']>();

vi.mock('@/modules/history/api/events/use-history-events-api', () => ({
  useHistoryEventsApi: (): object => ({ decodeTransactions, fetchTransactionsTask }),
}));

vi.mock('@/modules/core/tasks/use-task-handler', () => ({
  useTaskHandler: (): object => ({
    runTask: async (task: () => Promise<unknown>): Promise<Result<boolean, never>> => {
      await task();
      return ok(true);
    },
  }),
}));

vi.mock('@/modules/session/use-scheduler-state', () => ({
  useSchedulerState: (): object => ({ onHistoryFinished: vi.fn(), onHistoryStarted: vi.fn() }),
}));

vi.mock('./use-undecoded-transactions-status', () => ({
  UNDECODED_BREAKDOWN_ID: 'breakdown',
  useUndecodedTransactionsStatus: (): object => ({ fetchUndecodedTransactionsBreakdown: vi.fn(async () => {}) }),
}));

vi.mock('./use-refresh-handlers', () => ({
  useRefreshHandlers: (): object => ({}),
}));

vi.mock('./use-history-transaction-accounts', () => ({
  useHistoryTransactionAccounts: (): object => ({
    getAllAccounts: (): ChainAddress[] => get(accounts),
    getEvmAccounts: (): ChainAddress[] => get(accounts).filter(({ chain }) => chain !== 'solana'),
    getTransactionTypeFromChain: (chain: string): TransactionChainType => chain === 'solana' ? TransactionChainType.SOLANA : TransactionChainType.EVM,
  }),
}));

const eth = { address: '0x5A0b54D5dc17e0AadC383d2db43B0a0D3E029c4c', chain: 'eth' };
const op = { address: eth.address, chain: 'optimism' };
const ethId = accountSyncActivity.id(eth);
const opId = accountSyncActivity.id(op);

type RetryContext = ReturnType<typeof useRefreshTransactions> & ReturnType<typeof useTransactionRetries> & {
  orchestrator: ReturnType<typeof useTaskOrchestrator>;
};

function setup(): ReturnType<typeof withSetup<RetryContext>> {
  return withSetup(() => {
    useTransactionRetryScheduler();
    return {
      ...useRefreshTransactions(),
      ...useTransactionRetries(),
      orchestrator: useTaskOrchestrator(),
    };
  });
}

describe('transaction sync retries', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setActivePinia(createPinia());
    set(accounts, [eth, op]);
    failures.set(ethId, FailureCause.NETWORK);
    failures.set(opId, FailureCause.RATE_LIMITED);
    fetchTransactionsTask.mockImplementation(async ({ accounts: [{ address, blockchain }] }) => {
      assert(blockchain);
      const failureCause = failures.get(accountSyncActivity.id({ address, chain: blockchain }));
      if (failureCause)
        throw new IncompleteQueryError('Sync incomplete', { failureCause, status: 503 });
      return { taskId: 1 };
    });
    decodeTransactions.mockResolvedValue({ taskId: 2 });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
    failures.clear();
  });

  it('should batch only transient EVM failures, decode each affected chain once and stop after two retries', async () => {
    const other = { address: '0x8626f6940E2eb28930eFb4CeF49B2d1F2C9C1199', chain: 'eth' };
    const solana = { address: 'solana-address', chain: 'solana' };
    failures.set(accountSyncActivity.id(other), FailureCause.NETWORK);
    failures.set(accountSyncActivity.id(solana), FailureCause.NETWORK);
    set(accounts, [eth, other, op, solana, { ...eth, chain: 'base' }]);
    const { result: { pending, refreshTransactions, orchestrator } } = setup();
    await refreshTransactions({ payload: { accounts: get(accounts) } });
    await vi.advanceTimersByTimeAsync(599_999);
    expect(pending.size).toBe(3);
    expect(orchestrator.statusOf(historySyncActivity.kind).active).toBe(false);
    expect(fetchTransactionsTask).toHaveBeenCalledTimes(5);

    const originalEnd = fetchTransactionsTask.mock.calls[0][0].toTimestamp;
    failures.delete(ethId);
    failures.delete(accountSyncActivity.id(other));
    vi.clearAllMocks();
    await vi.advanceTimersByTimeAsync(30_001);
    expect(fetchTransactionsTask).toHaveBeenCalledTimes(3);
    assert(originalEnd);
    expect(fetchTransactionsTask.mock.calls[0][0].toTimestamp).toBeGreaterThan(originalEnd);
    expect(decodeTransactions.mock.calls).toEqual(expect.arrayContaining([['eth', false], ['optimism', false]]));
    expect(decodeTransactions).toHaveBeenCalledTimes(2);
    expect([...pending.keys()]).toEqual([opId]);
    expect(pending.get(opId)?.attempt).toBe(2);

    vi.clearAllMocks();
    await vi.advanceTimersByTimeAsync(29 * 60_000);
    expect(fetchTransactionsTask).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(60 * 60_000);
    expect(fetchTransactionsTask).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      accounts: [{ address: op.address, blockchain: op.chain }],
    }));
    expect(decodeTransactions).toHaveBeenCalledExactlyOnceWith('optimism', false);
    expect(pending.size).toBe(0);
    expect(orchestrator.snapshot().find(item => item.id === opId)).toMatchObject({ reason: 'Sync incomplete', status: ActivityStatus.FAILED });
  });

  it('should recover five failures among 111 accounts without querying the other 106 again', async () => {
    const failed = [eth, op, { ...eth, chain: 'polygon_pos' }, { ...eth, chain: 'monad' }, { address: '0x8626f6940E2eb28930eFb4CeF49B2d1F2C9C1199', chain: 'monad' }];
    for (const account of failed)
      failures.set(accountSyncActivity.id(account), FailureCause.NETWORK);
    set(accounts, [...failed, ...Array.from({ length: 106 }, (_, i) => ({ address: `0x${String(i + 1).padStart(40, '0')}`, chain: 'eth' }))]);

    const { result: { pending, refreshTransactions, orchestrator } } = setup();
    await refreshTransactions({ payload: { accounts: get(accounts) } });
    await vi.advanceTimersByTimeAsync(1);
    expect(fetchTransactionsTask).toHaveBeenCalledTimes(111);
    expect(pending.size).toBe(5);
    failures.clear();
    vi.clearAllMocks();
    await vi.advanceTimersByTimeAsync(60 * 60_000);
    expect(fetchTransactionsTask).toHaveBeenCalledTimes(5);
    expect(decodeTransactions).toHaveBeenCalledTimes(4);
    expect(pending.size).toBe(0);
    expect(orchestrator.snapshot().filter(activity => activity.status === ActivityStatus.FAILED)).toEqual([]);
  });

  it('should wait for another refresh to settle before starting due retries', async () => {
    const { result: { pending, refreshTransactions, orchestrator } } = setup();
    await refreshTransactions({ payload: { accounts: get(accounts) } });
    await vi.advanceTimersByTimeAsync(1);
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    orchestrator.submit({
      id: historySyncActivity.id(),
      kind: historySyncActivity.kind,
      run: async () => {
        await gate;
        return ok(undefined);
      },
      title: 'History refresh',
    });
    failures.clear();
    await vi.advanceTimersByTimeAsync(11 * 60_000);
    expect(pending.size).toBe(2);
    expect(fetchTransactionsTask).toHaveBeenCalledTimes(2);
    release();
    await vi.advanceTimersByTimeAsync(100);
    expect(fetchTransactionsTask).toHaveBeenCalledTimes(4);
    expect(pending.size).toBe(0);
  });

  it.each([FailureCause.AUTH, FailureCause.BAD_DATA, FailureCause.UNKNOWN, FailureCause.UNSUPPORTED])('should leave %s failures for the user', async (cause) => {
    failures.set(ethId, cause);
    set(accounts, [eth]);
    const { result: { pending, refreshTransactions } } = setup();
    await refreshTransactions({ payload: { accounts: [eth] } });
    await vi.advanceTimersByTimeAsync(60 * 60_000);
    expect(fetchTransactionsTask).toHaveBeenCalledOnce();
    expect(pending.size).toBe(0);
  });

  it('should never refill a chain purged after the failure', async () => {
    const { result: { pending, refreshTransactions, orchestrator } } = setup();
    await refreshTransactions({ payload: { accounts: get(accounts) } });
    await vi.advanceTimersByTimeAsync(1);
    expect(pending.size).toBe(2);
    orchestrator.submit({
      id: purgeActivity.id({ purgeable: Purgeable.TRANSACTIONS, value: eth.chain }),
      kind: purgeActivity.kind,
      run: async () => ok(undefined),
      title: 'Purge transactions',
    });
    failures.clear();
    vi.clearAllMocks();
    await vi.advanceTimersByTimeAsync(11 * 60_000);
    expect(fetchTransactionsTask).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      accounts: [{ address: op.address, blockchain: op.chain }],
    }));
    expect(pending.size).toBe(0);
  });

  it('should retire a manual rerun and an explicitly cancelled retry', async () => {
    const { result: { cancel, orchestrator, pending, refreshTransactions } } = setup();
    await refreshTransactions({ payload: { accounts: get(accounts) } });
    await vi.advanceTimersByTimeAsync(1);
    expect(pending.size).toBe(2);
    cancel(opId);
    failures.clear();
    expect(orchestrator.rerun(ethId).ok).toBe(true);
    await vi.advanceTimersByTimeAsync(60 * 60_000);
    expect(fetchTransactionsTask).toHaveBeenCalledTimes(3);
    expect(pending.size).toBe(0);
  });

  it('should drop removed or disabled accounts and forget all retries when the session ends', async () => {
    const { wrapper, result: { pending, refreshTransactions } } = setup();
    await refreshTransactions({ payload: { accounts: get(accounts) } });
    set(accounts, [op]);
    await vi.advanceTimersByTimeAsync(1);
    expect([...pending.keys()]).toEqual([opId]);
    wrapper.unmount();
    await vi.advanceTimersByTimeAsync(60 * 60_000);
    expect(pending.size).toBe(0);
    expect(fetchTransactionsTask).toHaveBeenCalledTimes(2);
  });
});
