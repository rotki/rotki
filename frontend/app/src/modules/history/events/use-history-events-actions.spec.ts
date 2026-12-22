import type { Exchange } from '@/modules/balances/types/exchanges';
import type { Collection } from '@/modules/core/common/collection';
import type { HistoryEventEntry, HistoryEventRow } from '@/modules/history/events/schemas';
import type { RepullingTransactionResult } from '@/modules/history/events/tx/use-history-transactions';
import { type Blockchain, HistoryEventEntryType, NotificationKind, Severity } from '@rotki/common';
import { startPromise } from '@shared/utils';
import { createTestExchange } from '@test/utils/create-data';
import { createMock } from '@test/utils/create-mock';
import { set } from '@vueuse/shared';
import flushPromises from 'flush-promises';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, type Mock, vi } from 'vitest';
import { effectScope, nextTick, ref, type Ref } from 'vue';
import { useHistoryStore } from '@/modules/history/use-history-store';
import { useHistoryEventsActions } from './use-history-events-actions';

const mockRefreshTransactions = vi.fn();
const mockCheckMissingEventsAndRedecode = vi.fn();
const mockNotify = vi.fn();
const mockRouterPush = vi.fn();
const mockFetchLocationLabels = vi.fn();
const mockFetchAssociatedLocations = vi.fn();
const mockRedecodeTargeted = vi.fn();

const mockRedecodeTransactions = vi.fn();

vi.mock('vue-router', async () => {
  const { ref } = await import('vue');
  return {
    useRoute: vi.fn().mockReturnValue(ref({ query: {} })),
    useRouter: vi.fn(() => ({
      currentRoute: ref({ path: '' }),
      push: mockRouterPush,
    })),
  };
});

vi.mock('@/modules/history/events/tx/use-history-transactions', () => ({
  useHistoryTransactions: vi.fn(() => ({
    refreshTransactions: mockRefreshTransactions,
  })),
}));

vi.mock('@/modules/history/events/tx/use-history-transaction-decoding', () => ({
  useHistoryTransactionDecoding: vi.fn(() => ({
    checkMissingEventsAndRedecode: mockCheckMissingEventsAndRedecode,
    fetchUndecodedTransactionsBreakdown: vi.fn(),
    redecodeTransactions: mockRedecodeTransactions,
  })),
}));

vi.mock('@/modules/history/events/tx/use-targeted-redecode', () => ({
  useTargetedRedecode: vi.fn(() => ({

    redecodeTargeted: mockRedecodeTargeted,
  })),
}));

vi.mock('@/modules/history/events/mapping/use-history-event-mappings', () => ({
  useHistoryEventMappings: vi.fn(() => ({
    refresh: vi.fn(),
  })),
}));

vi.mock('@/modules/history/use-decoding-status-store', () => ({
  useDecodingStatusStore: vi.fn(() => ({
    resetUndecodedTransactionsStatus: vi.fn(),
  })),
}));

vi.mock('@/modules/history/use-history-data-fetching', () => ({
  useHistoryDataFetching: vi.fn(() => ({
    fetchAssociatedLocations: mockFetchAssociatedLocations,
    fetchLocationLabels: mockFetchLocationLabels,
  })),
}));

vi.mock('@/modules/core/notifications/use-notifications-store', () => ({
  useNotificationsStore: vi.fn(() => ({
    removeMatching: vi.fn(),
  })),
}));

vi.mock('@/modules/core/notifications/use-notification-dispatcher', () => ({
  useNotificationDispatcher: vi.fn(() => ({
    notify: mockNotify,
  })),
}));

const mockMarkStale = vi.fn();

vi.mock('@/modules/history/events/use-history-events-auto-fetch', () => ({
  useHistoryEventsAutoFetch: vi.fn(() => ({ markStale: mockMarkStale })),
}));

describe('useHistoryEventsActions', () => {
  function createOptions(): {
    entryTypes: Ref<undefined>;
    refetch: Mock<() => Promise<void>>;
    groups: Ref<Collection<HistoryEventRow>>;
    onlyChains: Ref<Blockchain[]>;
  } {
    return {
      entryTypes: ref(undefined),
      refetch: vi.fn().mockResolvedValue(undefined),
      groups: ref<Collection<HistoryEventRow>>({ data: [], found: 0, limit: 10, total: 0 }),
      onlyChains: ref<Blockchain[]>([]),
    };
  }

  beforeEach(() => {
    setActivePinia(createPinia());
    mockRefreshTransactions.mockResolvedValue(undefined);
    mockCheckMissingEventsAndRedecode.mockResolvedValue(undefined);
    mockFetchLocationLabels.mockResolvedValue(undefined);
    mockFetchAssociatedLocations.mockResolvedValue(undefined);
    mockRedecodeTargeted.mockResolvedValue(undefined);
    mockRedecodeTransactions.mockResolvedValue(undefined);
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  describe('event modifications', () => {
    it('should route a modification through the auto-fetch reader rather than its own read', async () => {
      const options = createOptions();
      const scope = effectScope();
      scope.run(() => useHistoryEventsActions({
        ...options,
        mainPage: ref(true),
        shouldFetchEventsRegularly: ref(true),
      }));

      useHistoryStore().signalEventsModified();
      await nextTick();

      expect(mockMarkStale).toHaveBeenCalledOnce();
      expect(options.refetch).not.toHaveBeenCalled();
      scope.stop();
    });
  });

  describe('reading the table', () => {
    function mountWithControlledRead(): { refetch: Mock<() => Promise<void>>; finish: () => void; read: () => Promise<void> } {
      const resolvers: (() => void)[] = [];
      const refetch = vi.fn<() => Promise<void>>(async () => new Promise<void>((resolve) => {
        resolvers.push(resolve);
      }));
      const actions = useHistoryEventsActions({ ...createOptions(), refetch, mainPage: ref(false) });
      return {
        finish: (): void => resolvers.shift()?.(),
        read: actions.fetch.dataAndLocations,
        refetch,
      };
    }

    it('should never run two reads at once', async () => {
      const { finish, read, refetch } = mountWithControlledRead();

      startPromise(read());
      startPromise(read());
      await flushPromises();

      expect(refetch).toHaveBeenCalledOnce();

      finish();
      await flushPromises();

      expect(refetch).toHaveBeenCalledTimes(2);
    });

    it('should fold callers arriving during a read into one follow-up read', async () => {
      const { finish, read, refetch } = mountWithControlledRead();

      const first = read();
      const followers = [read(), read(), read()];
      await flushPromises();
      finish();
      await flushPromises();
      finish();
      await Promise.all([first, ...followers]);

      expect(refetch).toHaveBeenCalledTimes(2);
    });

    it('should read again for a caller arriving after the follow-up started', async () => {
      const { finish, read, refetch } = mountWithControlledRead();

      startPromise(read());
      startPromise(read());
      await flushPromises();
      finish();
      await flushPromises();
      startPromise(read());
      finish();
      await flushPromises();

      expect(refetch).toHaveBeenCalledTimes(3);
    });
  });

  describe('dialogHandlers.onRepullTransactions', () => {
    function createResult(newTransactionsCount: number, newTransactions: Record<string, string[]> = {}, newHistoryEventsCount: number = 0): RepullingTransactionResult {
      return { newHistoryEventsCount, newTransactions, newTransactionsCount };
    }

    it.each([
      ['complete', 'actions.repulling_transaction.success.decoded', Severity.INFO],
      ['pending', 'actions.repulling_transaction.pending', Severity.WARNING],
      ['unverified', 'actions.repulling_transaction.unverified', Severity.WARNING],
    ] as const)('should report a targeted retry as %s without a second decode or an empty hash link', async (decoding, message, severity) => {
      const { dialogHandlers } = useHistoryEventsActions(createOptions());
      await dialogHandlers.onRepullTransactions?.({ ...createResult(0), decoding, needsDecoding: true });
      expect(mockCheckMissingEventsAndRedecode).not.toHaveBeenCalled();
      expect(mockNotify).toHaveBeenCalledWith(expect.objectContaining({ action: undefined, message, severity }));
    });

    it('should call checkMissingEventsAndRedecode', async () => {
      const options = createOptions();
      const { dialogHandlers } = useHistoryEventsActions(options);

      await dialogHandlers.onRepullTransactions?.(createResult(0));

      expect(mockCheckMissingEventsAndRedecode).toHaveBeenCalled();
    });

    it('should show notification with no transactions message when count is 0', async () => {
      const options = createOptions();
      const { dialogHandlers } = useHistoryEventsActions(options);

      await dialogHandlers.onRepullTransactions?.(createResult(0));

      expect(mockNotify).toHaveBeenCalledWith({
        action: undefined,
        message: 'actions.repulling_transaction.success.no_tx_description',
        kind: NotificationKind.RESULT,
        severity: Severity.INFO,
        title: 'actions.repulling_transaction.task.title',
      });
    });

    it('should show notification with count when new transactions found', async () => {
      const options = createOptions();
      const { dialogHandlers } = useHistoryEventsActions(options);

      await dialogHandlers.onRepullTransactions?.(createResult(5, { eth: ['0xhash1', '0xhash2'] }));

      expect(mockNotify).toHaveBeenCalledWith(expect.objectContaining({
        severity: Severity.INFO,
        title: 'actions.repulling_transaction.task.title',
      }));
      expect(mockNotify.mock.calls[0][0].message).toContain('actions.repulling_transaction.success.description');
      expect(mockNotify.mock.calls[0][0].action).toBeDefined();
    });

    it('should report history events when only events were re-pulled', async () => {
      const options = createOptions();
      const { dialogHandlers } = useHistoryEventsActions(options);

      await dialogHandlers.onRepullTransactions?.(createResult(0, {}, 3));

      expect(mockNotify).toHaveBeenCalledWith({
        action: undefined,
        kind: NotificationKind.RESULT,
        message: 'actions.repulling_transaction.success.events_description::3',
        severity: Severity.INFO,
        title: 'actions.repulling_transaction.task.title',
      });
    });

    it('should report both transactions and history events', async () => {
      const options = createOptions();
      const { dialogHandlers } = useHistoryEventsActions(options);

      await dialogHandlers.onRepullTransactions?.(createResult(1, { eth: ['0xhash1'] }, 2));

      expect(mockNotify.mock.calls[0][0].message).toBe(
        'actions.repulling_transaction.success.description::1\nactions.repulling_transaction.success.events_description::2',
      );
    });

    it('should create action that navigates to history events with tx hashes', async () => {
      const options = createOptions();
      const { dialogHandlers } = useHistoryEventsActions(options);

      await dialogHandlers.onRepullTransactions?.(createResult(2, { eth: ['0xhash1'], optimism: ['0xhash2'] }));

      const notifyCall = mockNotify.mock.calls[0][0];
      expect(notifyCall.action).toBeDefined();

      await notifyCall.action.action();

      expect(mockRouterPush).toHaveBeenCalledWith({
        name: '/history/events/',
        query: {
          txRefs: ['0xhash1', '0xhash2'],
        },
      });
    });
  });

  describe('dialogHandlers.onRepullExchangeEvents', () => {
    it('should call refreshTransactions with exchanges payload', async () => {
      const options = createOptions();
      const { dialogHandlers } = useHistoryEventsActions(options);

      const exchanges: Exchange[] = [createTestExchange('kraken', 'My Kraken')];
      await dialogHandlers.onRepullExchangeEvents?.(exchanges);

      expect(mockRefreshTransactions).toHaveBeenCalledWith({
        disableEvmEvents: true,
        payload: {
          exchanges,
        },
        userInitiated: true,
      });
    });
  });

  describe('redecode paths refresh location labels', () => {
    it('should refresh location labels after evm redecode', async () => {
      const options = createOptions();
      const { redecode } = useHistoryEventsActions(options);

      await redecode.evm({ transactions: [{ location: 'ethereum', txRef: '0xabc' }] });

      expect(mockRedecodeTargeted).toHaveBeenCalled();
      expect(mockFetchLocationLabels).toHaveBeenCalled();
      expect(mockFetchAssociatedLocations).toHaveBeenCalled();
    });

    it('should refresh location labels after block-event redecode', async () => {
      const options = createOptions();
      const { redecode } = useHistoryEventsActions(options);

      await redecode.blocks({ blockNumbers: [123] });

      expect(mockRedecodeTargeted).toHaveBeenCalled();
      expect(mockFetchLocationLabels).toHaveBeenCalled();
      expect(mockFetchAssociatedLocations).toHaveBeenCalled();
    });

    it('should refresh location labels after page redecode with evm events', async () => {
      const options = createOptions();
      set(options.groups, {
        data: [createMock<Extract<HistoryEventEntry, { entryType: typeof HistoryEventEntryType.EVM_EVENT }>>({
          entryType: HistoryEventEntryType.EVM_EVENT,
          location: 'ethereum',
          txRef: '0xabc',
        })],
        found: 1,
        limit: 10,
        total: 1,
      });
      const { redecode } = useHistoryEventsActions(options);

      await redecode.page();

      expect(mockRedecodeTargeted).toHaveBeenCalled();
      expect(mockFetchLocationLabels).toHaveBeenCalled();
      expect(mockFetchAssociatedLocations).toHaveBeenCalled();
    });

    it('should refresh location labels after redecode by chain list', async () => {
      const options = createOptions();
      const { redecode } = useHistoryEventsActions(options);

      await redecode.by({ chains: ['eth'], type: 'chains' });

      expect(mockRedecodeTransactions).toHaveBeenCalledWith(['eth']);
      expect(mockFetchLocationLabels).toHaveBeenCalled();
      expect(mockFetchAssociatedLocations).toHaveBeenCalled();
    });

    it('should redecode everything straight away, the chain picker having asked, then refresh location labels', async () => {
      const options = createOptions();
      const { redecode } = useHistoryEventsActions(options);

      await redecode.all();

      expect(mockRedecodeTransactions).toHaveBeenCalled();
      expect(mockFetchLocationLabels).toHaveBeenCalled();
      expect(mockFetchAssociatedLocations).toHaveBeenCalled();
    });

    it('should refresh location labels exactly once after fetchAndRedecode with payload', async () => {
      const options = createOptions();
      const { fetch } = useHistoryEventsActions(options);

      await fetch.dataAndRedecode({ transactions: [{ location: 'ethereum', txRef: '0xabc' }] });

      expect(mockRedecodeTargeted).toHaveBeenCalled();
      expect(mockFetchLocationLabels).toHaveBeenCalledTimes(1);
      expect(mockFetchAssociatedLocations).toHaveBeenCalledTimes(1);
    });
  });
});
