import { get, set } from '@vueuse/shared';
import flushPromises from 'flush-promises';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { type EffectScope, effectScope, nextTick, reactive, type Ref, ref } from 'vue';
import { endSession } from '@/modules/core/session/session-lifecycle';
import { useHistoryWatchers } from './use-history-watchers';

const mockProcessing = ref<boolean>(false);
const mockFetchTransactionStatusSummary = vi.fn().mockResolvedValue(undefined);

vi.mock('@/modules/history/events/use-history-events-status', () => ({
  useHistoryEventsStatus: vi.fn((): { processing: Ref<boolean> } => ({
    processing: mockProcessing,
  })),
}));

vi.mock('@/modules/history/use-history-data-fetching', () => ({
  useHistoryDataFetching: vi.fn((): { fetchTransactionStatusSummary: () => Promise<void> } => ({
    fetchTransactionStatusSummary: mockFetchTransactionStatusSummary,
  })),
}));

const mockAcknowledgeModifications = vi.fn();
const mockSetPostProcessing = vi.fn<(running: boolean) => void>();
const mockEventsVersion = ref<number>(0);
const mockHasUnprocessedModifications = ref<boolean>(false);
const mockPostProcessing = ref<boolean>(false);

vi.mock('@/modules/history/use-history-store', () => ({
  useHistoryStore: vi.fn(() => {
    const store = reactive({
      acknowledgeModifications: mockAcknowledgeModifications,
      get eventsVersion(): number { return get(mockEventsVersion); },
      hasUnprocessedModifications: mockHasUnprocessedModifications,
      postProcessing: mockPostProcessing,
      setPostProcessing: mockSetPostProcessing,
    });
    return store;
  }),
}));

const mockTriggerAssetMovementAutoMatching = vi.fn().mockResolvedValue(undefined);

vi.mock('@/modules/history/events/use-unmatched-asset-movements', () => ({
  useUnmatchedAssetMovements: vi.fn((): { triggerAssetMovementAutoMatching: () => Promise<void> } => ({
    triggerAssetMovementAutoMatching: mockTriggerAssetMovementAutoMatching,
  })),
}));

const mockTriggerBridgeAutoMatching = vi.fn().mockResolvedValue(undefined);

vi.mock('@/modules/history/events/use-unmatched-bridge-transactions', () => ({
  useUnmatchedBridgeTransactions: vi.fn((): { triggerBridgeAutoMatching: () => Promise<void> } => ({
    triggerBridgeAutoMatching: mockTriggerBridgeAutoMatching,
  })),
}));

const mockTriggerHistoricalBalancesProcessing = vi.fn().mockResolvedValue(undefined);

vi.mock('@/modules/history/balances/use-historical-balances', () => ({
  useHistoricalBalances: vi.fn((): { triggerHistoricalBalancesProcessing: () => Promise<void> } => ({
    triggerHistoricalBalancesProcessing: mockTriggerHistoricalBalancesProcessing,
  })),
}));

const mockConnectedExchanges = ref<string[]>([]);

vi.mock('@/modules/balances/exchanges/use-connected-exchanges-store', () => ({
  useConnectedExchangesStore: vi.fn((): {
    connectedExchanges: Ref<string[]>;
    $id: string;
  } => ({
    $id: 'exchanges',
    connectedExchanges: mockConnectedExchanges,
  })),
}));

vi.mock('@/modules/core/common/use-ref-debounce', () => ({
  useRefWithDebounce: vi.fn((source: Ref<boolean>, _delay?: number): Ref<boolean> => source),
}));

vi.mock('@shared/utils', () => ({
  startPromise: vi.fn((promise: Promise<unknown>): void => {
    promise.then().catch((error: unknown) => console.error(error));
  }),
}));

vi.mock('es-toolkit', () => ({
  isEqual: vi.fn((a: unknown, b: unknown): boolean => JSON.stringify(a) === JSON.stringify(b)),
}));

describe('useHistoryWatchers', () => {
  let scope: EffectScope;

  beforeEach(() => {
    const pinia = createPinia();
    setActivePinia(pinia);

    vi.clearAllMocks();

    set(mockProcessing, false);
    set(mockEventsVersion, 0);
    set(mockHasUnprocessedModifications, false);
    set(mockPostProcessing, false);
    set(mockConnectedExchanges, []);

    scope = effectScope();
  });

  afterEach(() => {
    scope.stop();
  });

  function setupWatchers(): void {
    scope.run(() => {
      useHistoryWatchers();
    });
  }

  describe('transaction status summary watcher', () => {
    it('should fetch transaction status summary when processing changes', async () => {
      setupWatchers();
      await nextTick();

      set(mockProcessing, true);
      await nextTick();
      await flushPromises();

      expect(mockFetchTransactionStatusSummary).toHaveBeenCalled();
    });

    it('should fetch transaction status summary when connected exchanges change', async () => {
      setupWatchers();
      await nextTick();

      set(mockConnectedExchanges, ['kraken']);
      await nextTick();
      await flushPromises();

      expect(mockFetchTransactionStatusSummary).toHaveBeenCalled();
    });
  });

  describe('processing debounced watcher', () => {
    it('should run auto-matching before acknowledging modifications and triggering historical balances when processing goes from true to false', async () => {
      set(mockProcessing, true);

      setupWatchers();
      await nextTick();
      await flushPromises();

      vi.clearAllMocks();

      set(mockProcessing, false);
      await nextTick();
      await flushPromises();

      expect(mockTriggerAssetMovementAutoMatching).toHaveBeenCalledOnce();
      expect(mockTriggerBridgeAutoMatching).toHaveBeenCalledOnce();
      expect(mockAcknowledgeModifications).toHaveBeenCalledOnce();
      expect(mockTriggerHistoricalBalancesProcessing).toHaveBeenCalledOnce();
    });

    it('should not trigger reprocessing when processing goes from false to true', async () => {
      setupWatchers();
      await nextTick();

      vi.clearAllMocks();

      set(mockProcessing, true);
      await nextTick();
      await flushPromises();

      expect(mockAcknowledgeModifications).not.toHaveBeenCalled();
      expect(mockTriggerHistoricalBalancesProcessing).not.toHaveBeenCalled();
      expect(mockTriggerAssetMovementAutoMatching).not.toHaveBeenCalled();
      expect(mockTriggerBridgeAutoMatching).not.toHaveBeenCalled();
    });

    it('should wait for both matching tasks to finish before starting historical balances processing', async () => {
      set(mockProcessing, true);
      setupWatchers();
      await flushPromises();

      let finishAssetMatching!: () => void;
      let finishBridgeMatching!: () => void;
      let finishBalances!: () => void;
      mockTriggerAssetMovementAutoMatching.mockReturnValueOnce(new Promise<void>((resolve) => {
        finishAssetMatching = resolve;
      }));
      mockTriggerBridgeAutoMatching.mockReturnValueOnce(new Promise<void>((resolve) => {
        finishBridgeMatching = resolve;
      }));
      mockTriggerHistoricalBalancesProcessing.mockReturnValueOnce(new Promise<void>((resolve) => {
        finishBalances = resolve;
      }));

      set(mockProcessing, false);
      await flushPromises();

      expect(mockSetPostProcessing.mock.calls).toEqual([[true]]);
      expect(mockTriggerAssetMovementAutoMatching).toHaveBeenCalledOnce();
      expect(mockTriggerBridgeAutoMatching).not.toHaveBeenCalled();
      expect(mockTriggerHistoricalBalancesProcessing).not.toHaveBeenCalled();

      finishAssetMatching();
      await flushPromises();

      expect(mockTriggerBridgeAutoMatching).toHaveBeenCalledOnce();
      expect(mockAcknowledgeModifications).not.toHaveBeenCalled();
      expect(mockTriggerHistoricalBalancesProcessing).not.toHaveBeenCalled();
      expect(mockSetPostProcessing.mock.calls).toEqual([[true]]);

      finishBridgeMatching();
      await flushPromises();

      expect(mockAcknowledgeModifications).toHaveBeenCalledOnce();
      expect(mockTriggerHistoricalBalancesProcessing).toHaveBeenCalledOnce();
      expect(mockSetPostProcessing.mock.calls).toEqual([[true]]);

      finishBalances();
      await flushPromises();

      expect(mockSetPostProcessing.mock.calls).toEqual([[true], [false]]);
    });

    it('should end post-processing when historical balances processing fails', async () => {
      set(mockProcessing, true);
      setupWatchers();
      await flushPromises();
      const failure = new Error('balances failed');
      mockTriggerHistoricalBalancesProcessing.mockRejectedValueOnce(failure);
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      onTestFinished(() => warn.mockRestore());
      const unhandled = vi.fn<(reason: unknown) => void>();
      process.on('unhandledRejection', unhandled);

      set(mockProcessing, false);
      await vi.waitFor(() => expect(unhandled).toHaveBeenCalledWith(failure, expect.anything()));
      process.off('unhandledRejection', unhandled);

      expect(mockTriggerAssetMovementAutoMatching).toHaveBeenCalledOnce();
      expect(mockTriggerBridgeAutoMatching).toHaveBeenCalledOnce();
      expect(mockSetPostProcessing).toHaveBeenLastCalledWith(false);
    });
  });

  describe('debounced events version watcher', () => {
    it('should acknowledge and trigger reprocessing after 15s when events version changes', async () => {
      vi.useFakeTimers();

      set(mockHasUnprocessedModifications, true);

      setupWatchers();
      await nextTick();

      set(mockEventsVersion, 1);
      await nextTick();

      expect(mockAcknowledgeModifications).not.toHaveBeenCalled();

      await vi.advanceTimersByTimeAsync(15_000);
      await flushPromises();

      expect(mockAcknowledgeModifications).toHaveBeenCalledOnce();
      expect(mockTriggerHistoricalBalancesProcessing).toHaveBeenCalled();

      vi.useRealTimers();
    });

    it('should not reprocess when a pending call fires after the session ended and its watcher was disposed', async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      set(mockHasUnprocessedModifications, true);
      setupWatchers();
      await nextTick();
      set(mockEventsVersion, 1);
      await nextTick();

      endSession();
      scope.stop();
      await vi.advanceTimersByTimeAsync(15_000);
      await flushPromises();

      expect(mockAcknowledgeModifications).not.toHaveBeenCalled();
      expect(mockTriggerHistoricalBalancesProcessing).not.toHaveBeenCalled();
    });

    it('should not acknowledge when hasUnprocessedModifications is false', async () => {
      vi.useFakeTimers();

      set(mockHasUnprocessedModifications, false);

      setupWatchers();
      await nextTick();

      set(mockEventsVersion, 1);
      await nextTick();

      await vi.advanceTimersByTimeAsync(15_000);
      await flushPromises();

      expect(mockAcknowledgeModifications).not.toHaveBeenCalled();
      expect(mockTriggerHistoricalBalancesProcessing).not.toHaveBeenCalled();

      vi.useRealTimers();
    });

    it('should not reprocess while post-processing is running', async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });

      set(mockHasUnprocessedModifications, true);
      set(mockPostProcessing, true);

      setupWatchers();
      await nextTick();

      set(mockEventsVersion, 1);
      await nextTick();

      await vi.advanceTimersByTimeAsync(15_000);
      await flushPromises();

      expect(mockAcknowledgeModifications).not.toHaveBeenCalled();
      expect(mockTriggerHistoricalBalancesProcessing).not.toHaveBeenCalled();
    });

    it('should reprocess an edit held off during post-processing once post-processing ends', async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
        mockAcknowledgeModifications.mockReset();
        mockSetPostProcessing.mockReset();
      });
      mockAcknowledgeModifications.mockImplementation(() => set(mockHasUnprocessedModifications, false));
      mockSetPostProcessing.mockImplementation(running => set(mockPostProcessing, running));
      let finishBalances!: () => void;
      mockTriggerHistoricalBalancesProcessing.mockReturnValueOnce(new Promise<void>((resolve) => {
        finishBalances = resolve;
      }));
      set(mockProcessing, true);
      setupWatchers();
      await flushPromises();

      set(mockProcessing, false);
      await flushPromises();
      expect(mockTriggerHistoricalBalancesProcessing).toHaveBeenCalledOnce();

      // edited while the balances run started by post-processing is still going
      set(mockHasUnprocessedModifications, true);
      set(mockEventsVersion, 1);
      await vi.advanceTimersByTimeAsync(15_000);
      expect(mockTriggerHistoricalBalancesProcessing).toHaveBeenCalledOnce();

      finishBalances();
      await flushPromises();

      expect(mockSetPostProcessing).toHaveBeenLastCalledWith(false);
      expect(mockAcknowledgeModifications).toHaveBeenCalledTimes(2);
      expect(mockTriggerHistoricalBalancesProcessing).toHaveBeenCalledTimes(2);
    });
  });
});
