import type { useHistoryEventsApi } from '@/modules/history/api/events/use-history-events-api';
import type { NativeActivitySpec, RunBackendTask } from '@/modules/task-center/use-native-task';
import { createMock } from '@test/utils/create-mock';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok, type Result } from 'plainfp/result';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { IncompleteQueryError } from '@/modules/core/api/types/errors';
import { BackendCancelled, Cancelled, isCancellation, Skipped, type TaskError, TaskFailed } from '@/modules/core/tasks/task-result';
import { type ChainAddress, TransactionChainType } from '@/modules/history/events/event-payloads';
import { ActivityKind, ActivityStatus, makeActivityId } from '@/modules/task-center/core/types';
import { useTaskOrchestrator } from '@/modules/task-center/use-task-orchestrator';
import { accountSyncActivityId } from './sync.activity';
import { useTransactionSync } from './use-transaction-sync';

const mockNotifyError = vi.fn();
const mocks = vi.hoisted(() => ({
  decodeTransactionsTask: vi.fn(),
  fetchTransactionsTask: vi.fn(),
  statusOf: vi.fn(),
  submitTask: vi.fn(),
}));

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  useNotifications: vi.fn(() => ({ notifyError: mockNotifyError })),
}));

vi.mock('@/modules/task-center/use-native-task', () => ({
  useNativeTask: vi.fn(() => ({
    cancelByType: vi.fn(() => vi.fn()),
    reportProgress: vi.fn(),
    runTaskResult: vi.fn(),
    statusOf: mocks.statusOf,
    submitTask: mocks.submitTask,
  })),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: vi.fn(() => ({ getChainName: vi.fn((chain: string) => chain) })),
}));

vi.mock('@/modules/history/api/events/use-history-events-api', () => ({
  useHistoryEventsApi: vi.fn(() => createMock<ReturnType<typeof useHistoryEventsApi>>({ fetchTransactionsTask: mocks.fetchTransactionsTask })),
}));

vi.mock('@/modules/history/events/tx/use-history-transaction-decoding', () => ({
  useHistoryTransactionDecoding: vi.fn(() => ({ decodeTransactionsTask: mocks.decodeTransactionsTask })),
}));

vi.mock('@/modules/history/events/tx/use-history-transaction-accounts', () => ({
  useHistoryTransactionAccounts: vi.fn(() => ({ getTransactionTypeFromChain: vi.fn((chain: string) => {
    if (chain === 'btc')
      return TransactionChainType.BITCOIN;
    if (chain === 'solana')
      return TransactionChainType.SOLANA;
    return TransactionChainType.EVM;
  }) })),
}));

describe('useTransactionSync', () => {
  const account: ChainAddress = { address: '0xABC', chain: 'ethereum' };

  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    mocks.submitTask.mockResolvedValue(ok(undefined));
    mocks.statusOf.mockReturnValue({ lastOutcome: undefined });
  });

  describe('syncTransactionTask', () => {
    it('should submit a native TX_SYNC activity keyed by chain and address', async () => {
      const { syncTransactionTask } = useTransactionSync();
      await syncTransactionTask(account);

      expect(mocks.submitTask).toHaveBeenCalledOnce();
      expect(mocks.submitTask.mock.calls[0][0]).toMatchObject({
        id: makeActivityId(ActivityKind.TX_SYNC, 'ethereum', '0xABC'),
        kind: ActivityKind.TX_SYNC,
        rerunnable: true,
      });
    });

    it('should leave an actionable failure to its dock row', async () => {
      mocks.submitTask.mockResolvedValue(err(TaskFailed({ message: 'boom' })));

      const { syncTransactionTask } = useTransactionSync();
      await syncTransactionTask(account);

      expect(mockNotifyError).not.toHaveBeenCalled();
    });

    it('should fail an incomplete query without a notification, since the backend reports it', async () => {
      mocks.submitTask.mockResolvedValue(err(TaskFailed({
        cause: new IncompleteQueryError('Could not query all transactions'),
        message: 'Could not query all transactions',
      })));

      const { syncTransactionTask } = useTransactionSync();
      const outcome = await syncTransactionTask(account);

      assert(!outcome.ok);
      expect(mockNotifyError).not.toHaveBeenCalled();
    });

    it.each([
      ['a cancel from the backend', BackendCancelled({ message: 'backend cancelled' })],
      ['a cancel from the user', Cancelled({ message: 'cancelled' })],
      ['a task skipped for a missing api key', Skipped({ message: 'no api key' })],
    ])('should not notify on %s, which is nothing to act on', async (_case, error) => {
      mocks.submitTask.mockResolvedValue(err(error));

      const { syncTransactionTask } = useTransactionSync();
      await syncTransactionTask(account);

      expect(mockNotifyError).not.toHaveBeenCalled();
    });
  });

  describe('syncTransactionsByChains', () => {
    afterEach(() => {
      vi.useRealTimers();
    });

    it('should start Bitcoin and Solana while two EVM chains and their account slots are busy', async () => {
      const orchestrator = useTaskOrchestrator();
      const started: string[] = [];
      let release!: () => void;
      const pending = new Promise<void>((resolve) => {
        release = resolve;
      });
      mocks.submitTask.mockImplementation(async (spec: NativeActivitySpec) => {
        orchestrator.submit({
          ...spec,
          run: async () => {
            if (!spec.container)
              started.push(spec.id);
            await pending;
            return ok(undefined);
          },
        });
        return ok(undefined);
      });

      const accounts = ['eth', 'optimism', 'gnosis', 'btc', 'solana'].flatMap(chain =>
        ['first', 'second', 'third'].map(address => ({ address, chain })),
      );
      try {
        await useTransactionSync().syncTransactionsByChains(accounts);
        const expected = accounts.filter(({ address, chain }) =>
          chain === 'btc' || chain === 'solana' || (chain !== 'gnosis' && address !== 'third'),
        );
        expect(started.sort()).toEqual(expected.map(({ address, chain }) => accountSyncActivityId(chain, address)).sort());
      }
      finally {
        release();
        orchestrator.reset();
      }
    });

    it('should send every address of a refresh the same end, lagging behind the refresh start even when the queue runs them later', async () => {
      vi.useFakeTimers();
      vi.setSystemTime(new Date('2026-10-09T12:00:00Z'));
      const heldBackAccountRuns: NativeActivitySpec[] = [];
      mocks.submitTask.mockImplementation(async (spec: NativeActivitySpec) => {
        if (spec.container)
          return ok(undefined);

        heldBackAccountRuns.push(spec);
        return ok(undefined);
      });
      const sendThenSkip: RunBackendTask = async (task) => {
        await task();
        return err(Skipped({ message: 'stub' }));
      };

      const { syncTransactionsByChains } = useTransactionSync();
      await syncTransactionsByChains([
        { address: '0xAAA', chain: 'eth' },
        { address: '0xBBB', chain: 'eth' },
        { address: '0xCCC', chain: 'optimism' },
      ]);
      vi.setSystemTime(new Date('2026-10-09T12:05:00Z'));
      for (const spec of heldBackAccountRuns)
        await spec.run({ cancelled: (): boolean => false, report: vi.fn(), rerun: false, runTask: sendThenSkip });

      const expectedEnd = Date.parse('2026-10-09T12:00:00Z') / 1000 - 15;
      expect(mocks.fetchTransactionsTask).toHaveBeenCalledTimes(3);
      for (const [payload] of mocks.fetchTransactionsTask.mock.calls)
        expect(payload.toTimestamp).toBe(expectedEnd);
    });
  });

  describe('syncAndReDecodeEvents', () => {
    const chainId = makeActivityId(ActivityKind.TX_SYNC, 'eth');
    const accounts: ChainAddress[] = [
      { address: '0xAAA', chain: 'eth' },
      { address: '0xBBB', chain: 'eth' },
    ];

    let chainBodyRan: boolean;

    function runChainBody(...accountOutcomes: Result<void, TaskError>[]): void {
      let account = 0;
      mocks.submitTask.mockImplementation(async (spec: NativeActivitySpec) => {
        if (spec.id !== chainId)
          return accountOutcomes[account++] ?? ok(undefined);

        chainBodyRan = true;
        return spec.run({ cancelled: (): boolean => false, report: vi.fn(), rerun: false, runTask: vi.fn() });
      });
    }

    beforeEach(() => {
      chainBodyRan = false;
      runChainBody();
    });

    afterEach(() => {
      expect(chainBodyRan).toBe(true);
    });

    it('should complete when at least one account synced', async () => {
      runChainBody(err(TaskFailed({ message: 'boom' })), ok(undefined));
      const { syncAndReDecodeEvents } = useTransactionSync();

      const outcome = await syncAndReDecodeEvents('eth', { accounts, type: TransactionChainType.EVM });

      expect(outcome.ok).toBe(true);
    });

    it('should fail when every account failed, even though no child rejects', async () => {
      runChainBody(err(TaskFailed({ message: 'boom' })), err(TaskFailed({ message: 'boom' })));
      const { syncAndReDecodeEvents } = useTransactionSync();

      const outcome = await syncAndReDecodeEvents('eth', { accounts, type: TransactionChainType.EVM });

      assert(!outcome.ok);
      expect(outcome.error.message).toBe('boom');
    });

    it('should settle cancelled, not failed, when its accounts were cancelled', async () => {
      runChainBody(err(Cancelled({ message: 'stopped' })), err(BackendCancelled({ message: 'stopped' })));
      const { syncAndReDecodeEvents } = useTransactionSync();

      const outcome = await syncAndReDecodeEvents('eth', { accounts, type: TransactionChainType.EVM });

      assert(!outcome.ok);
      expect(isCancellation(outcome.error)).toBe(true);
    });

    it('should report a real failure over a cancellation when one account failed and the rest were cancelled', async () => {
      runChainBody(err(TaskFailed({ message: 'boom' })), err(Cancelled({ message: 'stopped' })));
      const { syncAndReDecodeEvents } = useTransactionSync();

      const outcome = await syncAndReDecodeEvents('eth', { accounts, type: TransactionChainType.EVM });

      assert(!outcome.ok);
      expect(isCancellation(outcome.error)).toBe(false);
    });

    it('should declare the chain activity as a container', async () => {
      const { syncAndReDecodeEvents } = useTransactionSync();

      await syncAndReDecodeEvents('eth', { accounts, type: TransactionChainType.EVM });

      expect(mocks.submitTask).toHaveBeenCalledWith(expect.objectContaining({ container: true, id: chainId }));
    });

    /** The decode's skip check, as the chain declared it. */
    async function decodeSkipWhen(): Promise<() => boolean> {
      const { syncAndReDecodeEvents } = useTransactionSync();
      await syncAndReDecodeEvents('eth', { accounts, type: TransactionChainType.EVM });

      const placement = mocks.decodeTransactionsTask.mock.calls[0][2];
      assert(placement?.skipWhen);
      return placement.skipWhen;
    }

    it('should skip the decode when every account\'s sync ended cancelled', async () => {
      mocks.statusOf.mockReturnValue({ lastOutcome: ActivityStatus.CANCELLED });

      expect((await decodeSkipWhen())()).toBe(true);
    });

    it('should still run the decode when any account\'s sync finished', async () => {
      mocks.statusOf.mockImplementation((_kind: ActivityKind, _chain: string, address: string) => ({
        lastOutcome: address === '0xAAA' ? ActivityStatus.CANCELLED : ActivityStatus.COMPLETE,
      }));

      expect((await decodeSkipWhen())()).toBe(false);
    });

    it('should make the decode wait for its accounts and for what the caller names, such as the undecoded count', async () => {
      const count = makeActivityId(ActivityKind.HISTORY_EVENTS, 'undecoded');
      const { syncTransactionsByChains } = useTransactionSync();

      await syncTransactionsByChains(accounts, undefined, [count]);

      const placement = mocks.decodeTransactionsTask.mock.calls[0][2];
      expect(placement?.deps).toStrictEqual([accountSyncActivityId('eth', '0xAAA'), accountSyncActivityId('eth', '0xBBB'), count]);
    });

    it('should ask about each account by the id its sync runs under before skipping the decode', async () => {
      mocks.statusOf.mockReturnValue({ lastOutcome: ActivityStatus.CANCELLED });
      (await decodeSkipWhen())();

      expect(mocks.statusOf).toHaveBeenCalledWith(ActivityKind.TX_SYNC, 'eth', '0xAAA');
      expect(mocks.statusOf).toHaveBeenCalledWith(ActivityKind.TX_SYNC, 'eth', '0xBBB');
    });
  });
});
