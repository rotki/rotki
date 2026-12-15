import { runSpecWith } from '@test/utils/mocks/native-task';
import { createPinia, setActivePinia } from 'pinia';
import { hasTag } from 'plainfp/tagged';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { createAccount } from '@/modules/accounts/create-account';
import { useBlockchainAccountsStore } from '@/modules/accounts/use-blockchain-accounts-store';
import { useBlockchainRefreshTimestampsStore } from '@/modules/balances/use-blockchain-refresh-timestamps-store';
import { Module } from '@/modules/session/use-module-enabled';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { type ActivityId, ActivityKind, makeActivityId } from '@/modules/task-center/core/types';
import { type NativeActivitySpec, useNativeTask } from '@/modules/task-center/use-native-task';
import { useBalanceFetching } from './use-balance-fetching';
import '@test/i18n';

const { refreshBlockchainBalances, detectDue, fetchAccounts, withDetection, skipReason, willDetect, queryBalancesAsync, snapshotDue, isSnapshotDue } = vi.hoisted(() => {
  const detectDue = { value: false };
  const snapshotDue = { value: true };
  return {
    detectDue,
    isSnapshotDue: vi.fn(async () => snapshotDue.value),
    snapshotDue,
    fetchAccounts: vi.fn().mockResolvedValue(undefined),
    queryBalancesAsync: vi.fn().mockResolvedValue({ taskId: 1 }),
    refreshBlockchainBalances: vi.fn().mockResolvedValue(undefined),
    skipReason: vi.fn().mockReturnValue('auto-detect-tokens disabled'),
    willDetect: vi.fn(() => detectDue.value),
    withDetection: vi.fn(async (pass: (detect: boolean) => Promise<unknown>) => pass(detectDue.value)),
  };
});

vi.mock('@/modules/balances/use-blockchain-balances', () => ({
  useBlockchainBalances: vi.fn().mockReturnValue({
    fetchBlockchainBalances: vi.fn().mockResolvedValue({}),
    refreshBlockchainBalances,
  }),
}));

vi.mock('@/modules/balances/use-snapshot-schedule', () => ({
  useSnapshotSchedule: (): { isSnapshotDue: typeof isSnapshotDue } => ({ isSnapshotDue }),
}));

vi.mock('@/modules/balances/blockchain/use-auto-token-detection', () => ({
  useAutoTokenDetection: (): { skipReason: typeof skipReason; willDetect: typeof willDetect; withDetection: typeof withDetection } => ({
    skipReason,
    willDetect,
    withDetection,
  }),
}));

vi.mock('@/modules/core/common/use-supported-chains', async () => {
  const { computed } = await import('vue');
  const { Blockchain } = await import('@rotki/common');
  return {
    useSupportedChains: vi.fn().mockReturnValue({
      supportedChains: computed(() => [
        { id: Blockchain.ETH, type: 'evm', name: 'Ethereum', image: '', nativeToken: 'ETH' },
        { id: Blockchain.BTC, type: 'bitcoin', name: 'Bitcoin', image: '', nativeToken: 'BTC' },
      ]),
      txEvmChains: computed(() => [
        { id: Blockchain.ETH, evmChainName: 'ethereum', type: 'evm', name: 'Ethereum', image: '', nativeToken: 'ETH' },
      ]),
    }),
  };
});

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  useNotifications: vi.fn().mockReturnValue({
    notifyError: vi.fn(),
  }),
  getErrorMessage: vi.fn(),
}));

const { runTask } = vi.hoisted(() => ({ runTask: vi.fn() }));

vi.mock('@/modules/task-center/use-native-task', async () => {
  const { ok } = await import('plainfp/result');
  runTask.mockImplementation(async (taskFn: () => Promise<unknown>): Promise<unknown> => {
    await taskFn();
    return ok({});
  });

  return {
    useNativeTask: vi.fn().mockReturnValue({
      statusOf: vi.fn().mockReturnValue({ active: false, everCompleted: false, pending: false, running: false }),
      // Run the submitted spec inline so `queryBalancesAsync` is actually reached.
      submitTask: vi.fn(runSpecWith(runTask)),
    }),
  };
});

vi.mock('@/modules/balances/api/use-balances-api', () => ({
  useBalancesApi: vi.fn().mockReturnValue({
    queryBalancesAsync,
  }),
}));

vi.mock('@/modules/assets/prices/use-price-task-manager', () => ({
  usePriceTaskManager: vi.fn().mockReturnValue({
    fetchExchangeRates: vi.fn().mockResolvedValue({}),
  }),
}));

vi.mock('@/modules/balances/manual/use-manual-balances', () => ({
  useManualBalances: vi.fn().mockReturnValue({
    fetchManualBalances: vi.fn().mockResolvedValue({}),
  }),
}));

vi.mock('@/modules/accounts/use-blockchain-account-management', () => ({
  useBlockchainAccountManagement: vi.fn().mockReturnValue({
    fetchAccounts,
  }),
}));

vi.mock('@/modules/banks/use-banks', () => ({
  useBanks: vi.fn().mockReturnValue({
    fetchBankBalances: vi.fn().mockResolvedValue(undefined),
    refreshBankConnections: vi.fn().mockResolvedValue(undefined),
  }),
}));

vi.mock('@/modules/balances/exchanges/use-exchanges', () => ({
  useExchanges: vi.fn().mockReturnValue({
    fetchConnectedExchangeBalances: vi.fn().mockResolvedValue({}),
  }),
}));

vi.mock('@/modules/statistics/use-statistics-data-fetching', () => ({
  useStatisticsDataFetching: vi.fn().mockReturnValue({
    fetchNetValue: vi.fn().mockResolvedValue({}),
  }),
}));

vi.mock('@/modules/assets/prices/use-price-refresh', () => ({
  usePriceRefresh: vi.fn().mockReturnValue({
    refreshPrices: vi.fn().mockResolvedValue({}),
  }),
}));

describe('useBalanceFetching', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  describe('fetchBalances', () => {
    it('should handle balance fetching', async () => {
      const { fetchBalances } = useBalanceFetching();
      await expect(fetchBalances()).resolves.not.toThrow();
    });
  });

  describe('autoRefresh', () => {
    it('should perform auto refresh of balances and prices', async () => {
      const { autoRefresh } = useBalanceFetching();
      await expect(autoRefresh()).resolves.not.toThrow();
    });

    /**
     * The periodic tick never asked a chain anything. `{ periodic: true }` went to
     * `refreshAccounts`, whose no-chain branch is a *cached* read (the DB, not the network), so
     * "Automatic balance refresh" only re-read what the backend had already written, and the
     * `periodic` refresh mode had no caller that could reach it.
     */
    it('should run a periodic refresh over every chain', async () => {
      refreshBlockchainBalances.mockClear();
      const { autoRefresh } = useBalanceFetching();

      await autoRefresh();

      expect(refreshBlockchainBalances).toHaveBeenCalledWith({}, 'periodic');
      // Accounts are re-read too, but as an accounts read. It no longer pretends to do more.
      expect(fetchAccounts).toHaveBeenCalledWith({ refreshEns: true });
    });
  });

  describe('refreshFromChain', () => {
    beforeEach(() => {
      refreshBlockchainBalances.mockClear();
      queryBalancesAsync.mockClear();
      withDetection.mockClear();
      isSnapshotDue.mockClear();
      detectDue.value = false;
      snapshotDue.value = true;
    });

    const chainIds = [makeActivityId(ActivityKind.BLOCKCHAIN_BALANCES, 'eth'), makeActivityId(ActivityKind.BLOCKCHAIN_BALANCES, 'btc')];
    const batchId = makeActivityId(ActivityKind.BLOCKCHAIN_BALANCES, 'run', 'batch');

    interface FollowUpOption {
      followUp?: (ids: ActivityId[], parent: ActivityId | undefined) => Promise<unknown>;
    }

    /** Makes the mocked chain refresh declare its follow-up the way the real batch does. */
    function declareFollowUp(): void {
      refreshBlockchainBalances.mockImplementationOnce(async (_payload: unknown, _mode: unknown, options?: FollowUpOption) => {
        await options?.followUp?.(chainIds, batchId);
      });
    }

    function snapshotSpec(): NativeActivitySpec<unknown> | undefined {
      return vi.mocked(useNativeTask().submitTask).mock.calls.map(([spec]) => spec).find(spec => spec.kind === ActivityKind.ALL_BALANCES);
    }

    it('should refresh every chain, without detection, when none is due', async () => {
      const { refreshFromChain } = useBalanceFetching();

      await refreshFromChain();

      expect(refreshBlockchainBalances).toHaveBeenCalledTimes(1);
      expect(refreshBlockchainBalances).toHaveBeenCalledWith({}, 'background', expect.objectContaining({ detect: false }));
    });

    /**
     * This used to split: fire detection for the EVM chains and separately refresh only
     * the non-EVM ones, because detection ended in its own balance read and refreshing an EVM chain
     * too would have queried it twice. Detection is now a stage inside each chain job that the
     * chain's own query follows, so it is one call for every chain either way.
     */
    it('should refresh every chain with detection when one is due', async () => {
      detectDue.value = true;
      const { refreshFromChain } = useBalanceFetching();

      await refreshFromChain();

      expect(refreshBlockchainBalances).toHaveBeenCalledTimes(1);
      expect(refreshBlockchainBalances).toHaveBeenCalledWith({}, 'background', expect.objectContaining({ detect: true }));
      // No chain list: the old branch narrowed to non-EVM chains here.
      expect(refreshBlockchainBalances).not.toHaveBeenCalledWith(
        expect.objectContaining({ blockchain: expect.anything() }),
        expect.anything(),
        expect.anything(),
      );
    });

    it.each([false, true])('should query all balances when the snapshot schedule is due (detect: %s)', async (detect) => {
      detectDue.value = detect;
      declareFollowUp();
      const { refreshFromChain } = useBalanceFetching();

      await refreshFromChain();

      expect(queryBalancesAsync).toHaveBeenCalledOnce();
    });

    /** The backend saves on `requested_save_data or should_save_balances`; a refresh only asks. */
    it('should ask for a snapshot rather than force one', async () => {
      declareFollowUp();
      const { refreshFromChain } = useBalanceFetching();

      await refreshFromChain();

      expect(queryBalancesAsync).toHaveBeenCalledWith({});
    });

    /**
     * Querying while chains were still repopulating is what wrote 0-value rows to net worth, so the
     * snapshot waits on every chain job by `deps`, under the batch that a logout or a cancel ends.
     */
    it('should declare the snapshot to depend on every chain job, under the batch', async () => {
      declareFollowUp();
      const { refreshFromChain } = useBalanceFetching();

      await refreshFromChain();

      const spec = snapshotSpec();
      assert(spec !== undefined);
      expect(spec.deps).toStrictEqual(chainIds);
      expect(spec.parent).toBe(batchId);
    });

    /** On the bare id, a forced save during the load would join this query and not force anything. */
    it('should give the snapshot its own id, apart from a forced save', async () => {
      declareFollowUp();
      const { fetchBalances, refreshFromChain } = useBalanceFetching();

      await refreshFromChain();
      await fetchBalances({ saveData: true });

      const ids = vi.mocked(useNativeTask().submitTask).mock.calls.map(([spec]) => spec).filter(spec => spec.kind === ActivityKind.ALL_BALANCES).map(spec => spec.id);
      expect(new Set(ids).size).toBe(2);
    });

    it('should declare no snapshot when the schedule is not due', async () => {
      snapshotDue.value = false;
      const { refreshFromChain } = useBalanceFetching();

      await refreshFromChain();

      expect(refreshBlockchainBalances).toHaveBeenCalledWith({}, 'background', expect.objectContaining({ followUp: undefined }));
      expect(queryBalancesAsync).not.toHaveBeenCalled();
    });

    it('should skip the snapshot when one was saved while the chains ran', async () => {
      isSnapshotDue.mockResolvedValueOnce(true).mockResolvedValueOnce(false);
      declareFollowUp();
      const { refreshFromChain } = useBalanceFetching();

      await refreshFromChain();

      const submit = vi.mocked(useNativeTask().submitTask).mock;
      const index = submit.calls.findIndex(([spec]) => spec.kind === ActivityKind.ALL_BALANCES);
      const outcome: unknown = await submit.results[index]?.value;
      assert(typeof outcome === 'object' && outcome !== null && 'error' in outcome);
      expect(hasTag(outcome.error, 'Skipped')).toBe(true);
      expect(queryBalancesAsync).not.toHaveBeenCalled();
    });

    it('should not ask for a snapshot when the chain refresh throws', async () => {
      refreshBlockchainBalances.mockRejectedValueOnce(new Error('chains failed'));
      const { refreshFromChain } = useBalanceFetching();

      await expect(refreshFromChain()).rejects.toThrow('chains failed');

      expect(queryBalancesAsync).not.toHaveBeenCalled();
    });
  });

  describe('fetchCached', () => {
    /** Accounts land for each chain, with a refresh timestamp only where the chain had cached balances. */
    function cacheChains(chains: Record<string, number | undefined>): void {
      fetchAccounts.mockImplementationOnce(async () => {
        for (const [chain, timestamp] of Object.entries(chains)) {
          useBlockchainAccountsStore().updateAccounts(chain, [
            createAccount({ address: '0x49ff149D649769033d43783E7456F626862CD160', label: null, tags: null }, chain),
          ]);
          if (timestamp !== undefined)
            useBlockchainRefreshTimestampsStore().updateTimestamps({ [chain]: timestamp });
        }
      });
    }

    it('should report cached balances when every chain with accounts had them', async () => {
      cacheChains({ eth: 1_700_000_000, optimism: 1_700_000_000 });

      expect(await useBalanceFetching().fetchCached()).toBe(true);
    });

    it('should report cached balances when another chain has no refresh timestamp', async () => {
      cacheChains({ eth: 1_700_000_000, optimism: undefined });

      expect(await useBalanceFetching().fetchCached()).toBe(true);
    });

    it('should report no cached balances when no chain with accounts had them', async () => {
      cacheChains({ eth: undefined, optimism: undefined });

      expect(await useBalanceFetching().fetchCached()).toBe(false);
    });

    it('should report cached balances while the eth2 validators are not known', async () => {
      const settings = useSettingsRepo();
      settings.updateGeneral({ ...settings.general, activeModules: [Module.ETH2] });
      cacheChains({ eth: 1_700_000_000 });

      expect(await useBalanceFetching().fetchCached()).toBe(true);
    });

    it('should report no cached balances with no accounts at all', async () => {
      expect(await useBalanceFetching().fetchCached()).toBe(false);
    });
  });
});
