import type { TablePaginationData } from '@rotki/ui-library';
import type { useHistoryEventsApi } from '@/modules/history/api/events/use-history-events-api';
import type { HistoryEventNavigationRequest } from '@/modules/history/events/use-history-event-navigation';
import { createMock } from '@test/utils/create-mock';
import { get, set } from '@vueuse/shared';
import flushPromises from 'flush-promises';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, type ComputedRef, type EffectScope, effectScope, nextTick, type Ref, ref } from 'vue';

const mockRouterPush = vi.fn().mockResolvedValue(undefined);
const mockRouterReplace = vi.fn().mockResolvedValue(undefined);
const mockGetHistoryEventGroupPosition = vi.fn();
const mockNotify = vi.fn();

const { useRouteMock, useRouterMock } = vi.hoisted(() => ({
  useRouteMock: vi.fn(),
  useRouterMock: vi.fn(),
}));

vi.mock('vue-router', () => ({
  useRoute: useRouteMock,
  useRouter: useRouterMock,
}));

vi.mock('@/modules/history/api/events/use-history-events-api', () => ({
  useHistoryEventsApi: vi.fn(() => createMock<ReturnType<typeof useHistoryEventsApi>>({
    getHistoryEventGroupPosition: mockGetHistoryEventGroupPosition,
  })),
}));

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  useNotifications: vi.fn((): { notifyError: typeof mockNotify } => ({
    notifyError: mockNotify,
  })),
}));

let mockRoute: Ref<{ name: string; query: Record<string, unknown> }>;

function setupMockRoute(name: string = '/history/events/', query: Record<string, unknown> = {}): void {
  mockRoute = ref({ name, query });
  useRouteMock.mockReturnValue(mockRoute);
  useRouterMock.mockReturnValue({ currentRoute: mockRoute, push: mockRouterPush, replace: mockRouterReplace });
}

/**
 * Drives one refetch of the pagination system the consumer waits on.
 *
 * @remarks
 * A deferred push does not happen when the position is known, it happens when the refetch that
 * position belongs to has settled. Nothing pushes until `loading` has gone true and back to false.
 */
async function runPaginationLoadCycle(loading: Ref<boolean>): Promise<void> {
  set(loading, true);
  await flushPromises();
  set(loading, false);
  await flushPromises();
}

describe('use-history-event-navigation-consumer', () => {
  let scope: EffectScope;

  beforeEach(() => {
    scope = effectScope();
    setupMockRoute();
    vi.clearAllMocks();
  });

  afterEach(async () => {
    scope.stop();
    await nextTick();
  });

  async function importFresh(): Promise<{
    useHistoryEventNavigation: typeof import('./use-history-event-navigation')['useHistoryEventNavigation'];
    useHistoryEventNavigationConsumer: typeof import('./use-history-event-navigation-consumer')['useHistoryEventNavigationConsumer'];
  }> {
    vi.resetModules();
    const [navigation, consumer] = await Promise.all([
      import('./use-history-event-navigation'),
      import('./use-history-event-navigation-consumer'),
    ]);
    return {
      useHistoryEventNavigation: navigation.useHistoryEventNavigation,
      useHistoryEventNavigationConsumer: consumer.useHistoryEventNavigationConsumer,
    };
  }

  function createPagination(limit: number = 10): ComputedRef<TablePaginationData> {
    return computed<TablePaginationData>(() => ({
      limit,
      page: 1,
      total: 100,
    }));
  }

  describe('hasEventHighlight', () => {
    async function importHasEventHighlight(): Promise<typeof import('./use-history-event-navigation-consumer')['hasEventHighlight']> {
      vi.resetModules();
      return (await import('./use-history-event-navigation-consumer')).hasEventHighlight;
    }

    it.each<[string, HistoryEventNavigationRequest]>([
      ['an asset movement', { highlightedAssetMovement: 1, targetGroupIdentifier: 'group-1' }],
      ['an accounting event', { highlightedAccountingEvent: 2, targetGroupIdentifier: 'group-1' }],
      ['a potential match', { highlightedPotentialMatch: 3, targetGroupIdentifier: 'group-1' }],
      ['a negative balance event', { highlightedNegativeBalanceEvent: 4, targetGroupIdentifier: 'group-1' }],
      ['an internal tx conflict', { highlightedInternalTxConflict: 'conflict-1', targetGroupIdentifier: 'group-1' }],
    ])('should report %s as an event highlight', async (_name, request) => {
      const hasEventHighlight = await importHasEventHighlight();

      expect(hasEventHighlight(request)).toBe(true);
    });

    it('should report a request carrying only its target group as no event highlight', async () => {
      const hasEventHighlight = await importHasEventHighlight();

      expect(hasEventHighlight({ targetGroupIdentifier: 'group-1' })).toBe(false);
    });

    it('should not count a filter or a fallback as an event highlight', async () => {
      const hasEventHighlight = await importHasEventHighlight();

      expect(hasEventHighlight({ assetFilter: 'ETH', preserveFilters: true, targetGroupIdentifier: 'group-1' })).toBe(false);
    });
  });

  describe('composable-based navigation', () => {
    it('should resolve position, calculate page, and navigate with asset movement highlight', async () => {
      mockGetHistoryEventGroupPosition.mockResolvedValue(25);

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        const { requestNavigation } = useHistoryEventNavigation();

        requestNavigation({
          highlightedAssetMovement: 100,
          targetGroupIdentifier: 'group-1',
        });
      });

      await flushPromises();

      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledWith('group-1', undefined);
      expect(mockRouterPush).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: {
          highlightedAssetMovement: '100',
          limit: '10',
          page: '3',
        },
      });
    });

    it('should keep asset-filter navigation active until the target page finishes loading', async () => {
      mockGetHistoryEventGroupPosition.mockResolvedValue(25);
      setupMockRoute('/history/events/', { location: 'kraken' });
      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const loading = ref<boolean>(false);
      const navigation = scope.run(() => {
        useHistoryEventNavigationConsumer(createPagination(10), undefined, loading);
        return useHistoryEventNavigation();
      });
      assert(navigation);
      navigation.requestNavigation({
        assetFilter: 'ETH',
        highlightedAccountingEvent: 123,
        targetGroupIdentifier: 'group-1',
      });
      await flushPromises();

      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledWith('group-1', { asset: 'ETH' });
      expect(mockRouterPush).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: { asset: 'ETH', highlightedAccountingEvent: '123', limit: '10', page: '3' },
      });
      expect(get(navigation.isNavigating)).toBe(true);
      await runPaginationLoadCycle(loading);
      expect(get(navigation.isNavigating)).toBe(false);
    });

    it('should keep a newer request pending when an older asset-filter load finishes', async () => {
      let finishPosition = (_position: number): void => {};
      mockGetHistoryEventGroupPosition.mockResolvedValueOnce(20).mockImplementationOnce(async () =>
        new Promise<number>((resolve) => {
          finishPosition = resolve;
        }));
      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const loading = ref<boolean>(false);
      scope.run(() => useHistoryEventNavigationConsumer(createPagination(), undefined, loading));
      const navigation = scope.run(() => useHistoryEventNavigation());
      assert(navigation);
      navigation.requestNavigation({ assetFilter: 'ETH', highlightedAccountingEvent: 123, targetGroupIdentifier: 'older' });
      await flushPromises();
      expect(mockRouterPush).toHaveBeenCalledOnce();

      navigation.requestNavigation({ highlightedAccountingEvent: 456, targetGroupIdentifier: 'newer' });
      await flushPromises();
      const newerRequest = get(navigation.pendingNavigation);
      assert(newerRequest);
      try {
        expect(mockGetHistoryEventGroupPosition).toHaveBeenLastCalledWith('newer', undefined);
        await runPaginationLoadCycle(loading);
        expect(get(navigation.pendingNavigation)).toBe(newerRequest);
        expect(get(navigation.isNavigating)).toBe(true);
        expect(mockRouterPush).toHaveBeenCalledOnce();
      }
      finally {
        finishPosition(40);
        await flushPromises();
      }
      expect(mockRouterPush).toHaveBeenLastCalledWith({
        force: true,
        name: '/history/events/',
        query: { highlightedAccountingEvent: '456', limit: '10', page: '5' },
      });
      expect(get(navigation.pendingNavigation)).toBeUndefined();
      expect(get(navigation.isNavigating)).toBe(false);
    });

    it('should navigate with potential match highlight', async () => {
      mockGetHistoryEventGroupPosition.mockResolvedValue(0);

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        const { requestNavigation } = useHistoryEventNavigation();

        requestNavigation({
          highlightedPotentialMatch: 200,
          targetGroupIdentifier: 'group-2',
        });
      });

      await flushPromises();

      expect(mockRouterPush).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: {
          highlightedPotentialMatch: '200',
          limit: '10',
          page: '1',
        },
      });
    });

    it('should navigate with negative balance highlight', async () => {
      mockGetHistoryEventGroupPosition.mockResolvedValue(15);

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        const { requestNavigation } = useHistoryEventNavigation();

        requestNavigation({
          highlightedNegativeBalanceEvent: 300,
          targetGroupIdentifier: 'group-3',
        });
      });

      await flushPromises();

      expect(mockRouterPush).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: {
          highlightedNegativeBalanceEvent: '300',
          limit: '10',
          page: '2',
        },
      });
    });

    it('should navigate with multiple highlight types', async () => {
      mockGetHistoryEventGroupPosition.mockResolvedValue(5);

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        const { requestNavigation } = useHistoryEventNavigation();

        requestNavigation({
          highlightedAssetMovement: 100,
          highlightedPotentialMatch: 200,
          targetGroupIdentifier: 'group-4',
        });
      });

      await flushPromises();

      expect(mockRouterPush).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: {
          highlightedAssetMovement: '100',
          highlightedPotentialMatch: '200',
          limit: '10',
          page: '1',
        },
      });
    });

    it('should highlight the group when no event highlight is requested', async () => {
      mockGetHistoryEventGroupPosition.mockResolvedValue(0);

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        const { requestNavigation } = useHistoryEventNavigation();

        requestNavigation({ targetGroupIdentifier: 'group-5' });
      });

      await flushPromises();

      expect(mockRouterPush).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: {
          highlightedGroupIdentifier: 'group-5',
          limit: '10',
          page: '1',
        },
      });
    });

    it('should calculate page correctly based on pagination limit', async () => {
      mockGetHistoryEventGroupPosition.mockResolvedValue(49);

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(25);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        const { requestNavigation } = useHistoryEventNavigation();

        requestNavigation({ targetGroupIdentifier: 'group-6' });
      });

      await flushPromises();

      expect(mockRouterPush).toHaveBeenCalledWith(
        expect.objectContaining({
          query: expect.objectContaining({
            limit: '25',
            page: '2',
          }),
        }),
      );
    });

    it('should call consumeNavigation after successful navigation', async () => {
      mockGetHistoryEventGroupPosition.mockResolvedValue(0);

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      const composable = scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        return useHistoryEventNavigation();
      })!;

      composable.requestNavigation({ targetGroupIdentifier: 'group-1' });
      expect(get(composable.isNavigating)).toBe(true);

      await flushPromises();

      expect(get(composable.isNavigating)).toBe(false);
      expect(get(composable.pendingNavigation)).toBeUndefined();
    });

    it('should notify and consume on API error', async () => {
      mockGetHistoryEventGroupPosition.mockRejectedValue(new Error('API failure'));

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      const composable = scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        return useHistoryEventNavigation();
      })!;

      composable.requestNavigation({ targetGroupIdentifier: 'group-bad' });
      await flushPromises();

      expect(mockNotify).toHaveBeenCalledWith(
        expect.any(String),
        'API failure',
      );
      expect(get(composable.isNavigating)).toBe(false);
      expect(get(composable.pendingNavigation)).toBeUndefined();
    });

    it('should discard stale request after API returns', async () => {
      let resolveSupersededRequest: (value: number) => void;
      const firstPromise = new Promise<number>((resolve) => {
        resolveSupersededRequest = resolve;
      });
      mockGetHistoryEventGroupPosition.mockReturnValueOnce(firstPromise);
      mockGetHistoryEventGroupPosition.mockResolvedValueOnce(0);

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      const composable = scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        return useHistoryEventNavigation();
      })!;

      composable.requestNavigation({ targetGroupIdentifier: 'group-slow' });
      await nextTick();

      composable.requestNavigation({ targetGroupIdentifier: 'group-fast' });
      await flushPromises();

      resolveSupersededRequest!(5);
      await flushPromises();

      const pushCalls = mockRouterPush.mock.calls.filter(
        (call: any[]) => call[0].force === true,
      );
      expect(pushCalls).toHaveLength(1);
      expect(pushCalls[0][0].query).toEqual(
        expect.objectContaining({ page: '1' }),
      );
    });

    it('should skip processing when pendingNavigation is undefined', async () => {
      const { useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
      });

      await flushPromises();

      expect(mockGetHistoryEventGroupPosition).not.toHaveBeenCalled();
      expect(mockRouterPush).not.toHaveBeenCalled();
    });

    it('should try fallback when position is -1', async () => {
      mockGetHistoryEventGroupPosition.mockResolvedValueOnce(-1);
      mockGetHistoryEventGroupPosition.mockResolvedValueOnce(5);

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        const { requestNavigation } = useHistoryEventNavigation();

        requestNavigation({
          fallbacks: [{
            highlightedAssetMovement: 100,
            targetGroupIdentifier: 'group-fallback',
          }],
          highlightedPotentialMatch: 200,
          targetGroupIdentifier: 'group-primary',
        });
      });

      await flushPromises();

      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledTimes(2);
      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledWith('group-primary', undefined);
      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledWith('group-fallback', undefined);

      expect(mockRouterPush).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: {
          highlightedAssetMovement: '100',
          limit: '10',
          page: '1',
        },
      });
    });

    it('should clear highlights when position is -1 and no fallbacks remain', async () => {
      setupMockRoute('/history/events/', {
        highlightedAssetMovement: '100',
      });
      mockGetHistoryEventGroupPosition.mockResolvedValue(-1);

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        const { requestNavigation } = useHistoryEventNavigation();

        requestNavigation({
          highlightedAssetMovement: 100,
          targetGroupIdentifier: 'group-not-found',
        });
      });

      await flushPromises();

      expect(mockRouterReplace).toHaveBeenCalled();
    });

    it('should not notify on error when preserveFilters is true', async () => {
      mockGetHistoryEventGroupPosition.mockRejectedValue(new Error('API failure'));

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      const composable = scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
        return useHistoryEventNavigation();
      })!;

      composable.requestNavigation({
        highlightedAssetMovement: 100,
        preserveFilters: true,
        targetGroupIdentifier: 'group-filtered',
      });
      await flushPromises();

      expect(mockNotify).not.toHaveBeenCalled();
      expect(get(composable.isNavigating)).toBe(false);
    });

    it('should preserve route query when preserveFilters is true', async () => {
      setupMockRoute('/history/events/', {
        eventTypes: 'deposit',
        limit: '25',
        page: '2',
      });
      mockGetHistoryEventGroupPosition.mockResolvedValue(30);

      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(25);
      const loading = ref<boolean>(false);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination, undefined, loading);
        const { requestNavigation } = useHistoryEventNavigation();

        requestNavigation({
          highlightedAssetMovement: 100,
          preserveFilters: true,
          targetGroupIdentifier: 'group-filtered',
        });
      });

      await runPaginationLoadCycle(loading);

      expect(mockRouterPush).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: expect.objectContaining({
          eventTypes: 'deposit',
          highlightedAssetMovement: '100',
          limit: '25',
          page: '2',
        }),
      });
    });
  });

  describe('route-based navigation', () => {
    it('should consume a missing route target without looking it up twice', async () => {
      setupMockRoute('/history/events/', { targetGroupIdentifier: 'missing', highlightedNegativeBalanceEvent: '500', asset: 'ETH' });
      mockRouterReplace.mockImplementationOnce(async ({ query }: { query: Record<string, unknown> }) => {
        set(mockRoute, { name: '/history/events/', query });
      });
      mockGetHistoryEventGroupPosition.mockResolvedValue(-1);
      const { useHistoryEventNavigationConsumer } = await importFresh();
      scope.run(() => useHistoryEventNavigationConsumer(createPagination()));
      await flushPromises();
      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledTimes(1);
      expect(get(mockRoute).query).toEqual({ asset: 'ETH' });
    });

    it('should preserve both route highlights with one position lookup', async () => {
      setupMockRoute('/history/events/', { targetGroupIdentifier: 'group-1', highlightedAccountingEvent: '100', highlightedNegativeBalanceEvent: '500' });
      mockGetHistoryEventGroupPosition.mockResolvedValue(0);
      const { useHistoryEventNavigationConsumer } = await importFresh();
      scope.run(() => useHistoryEventNavigationConsumer(createPagination()));
      await flushPromises();
      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledTimes(1);
      expect(mockRouterReplace).toHaveBeenCalledWith(expect.objectContaining({ query: expect.objectContaining({ highlightedAccountingEvent: '100', highlightedNegativeBalanceEvent: '500' }) }));
    });

    it('should keep the kind of issue the event is highlighted for', async () => {
      setupMockRoute('/history/events/', { highlightedIssueKind: 'missing_price', highlightedNegativeBalanceEvent: '500', targetGroupIdentifier: 'group-1' });
      mockGetHistoryEventGroupPosition.mockResolvedValue(0);
      const { useHistoryEventNavigationConsumer } = await importFresh();
      scope.run(() => useHistoryEventNavigationConsumer(createPagination()));
      await flushPromises();
      expect(mockRouterReplace).toHaveBeenCalledWith(expect.objectContaining({ query: expect.objectContaining({ highlightedIssueKind: 'missing_price', highlightedNegativeBalanceEvent: '500' }) }));
    });

    it('should replace the deep-link entry so one Back leaves the page', async () => {
      setupMockRoute('/history/events/', {
        asset: 'ETH',
        highlightedNegativeBalanceEvent: '123',
        targetGroupIdentifier: 'kraken-withdrawal-0',
      });
      mockGetHistoryEventGroupPosition.mockResolvedValue(10);
      mockRouterReplace.mockImplementationOnce(async ({ query }: { query: Record<string, unknown> }) => {
        set(mockRoute, { name: '/history/events/', query });
      });

      const { useHistoryEventNavigationConsumer } = await importFresh();
      scope.run(() => useHistoryEventNavigationConsumer(createPagination(10)));
      await flushPromises();

      // No entry is added, so the one behind the normalized route is the page the user came from.
      expect(mockRouterPush).not.toHaveBeenCalled();
      expect(mockRouterReplace).toHaveBeenCalledOnce();
      expect(get(mockRoute).query).toEqual({
        asset: 'ETH',
        highlightedNegativeBalanceEvent: '123',
        limit: '10',
        page: '2',
      });
    });

    it('should still push a highlight requested from the page itself', async () => {
      mockGetHistoryEventGroupPosition.mockResolvedValue(0);
      const { useHistoryEventNavigation, useHistoryEventNavigationConsumer } = await importFresh();

      scope.run(() => {
        useHistoryEventNavigationConsumer(createPagination(10));
        useHistoryEventNavigation().requestNavigation({ highlightedNegativeBalanceEvent: 7, targetGroupIdentifier: 'group-1' });
      });
      await flushPromises();

      expect(mockRouterReplace).not.toHaveBeenCalled();
      expect(mockRouterPush).toHaveBeenCalledOnce();
    });

    it('should trigger navigation from route query params', async () => {
      setupMockRoute('/history/events/', {
        targetGroupIdentifier: 'group-route',
        highlightedNegativeBalanceEvent: '500',
      });
      mockGetHistoryEventGroupPosition.mockResolvedValue(10);

      const { useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
      });

      await flushPromises();

      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledWith('group-route', undefined);
      expect(mockRouterReplace).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: {
          highlightedNegativeBalanceEvent: '500',
          limit: '10',
          page: '2',
        },
      });
    });

    it('should keep the asset filter and compute the page within the filtered view', async () => {
      setupMockRoute('/history/events/', {
        asset: 'ETH',
        highlightedNegativeBalanceEvent: '500',
        targetGroupIdentifier: 'group-route',
      });
      mockGetHistoryEventGroupPosition.mockResolvedValue(10);

      const { useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
      });

      await flushPromises();

      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledWith('group-route', { asset: 'ETH' });
      expect(mockRouterReplace).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: {
          asset: 'ETH',
          highlightedNegativeBalanceEvent: '500',
          limit: '10',
          page: '2',
        },
      });
    });

    it('should keep the balance overlay on when the route query carries it', async () => {
      setupMockRoute('/history/events/', {
        highlightedNegativeBalanceEvent: '500',
        overlay: 'balance',
        targetGroupIdentifier: 'group-route',
      });
      mockGetHistoryEventGroupPosition.mockResolvedValue(10);

      const { useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
      });

      await flushPromises();

      expect(mockRouterReplace).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: {
          highlightedNegativeBalanceEvent: '500',
          limit: '10',
          overlay: 'balance',
          page: '2',
        },
      });
    });

    it('should keep the cost basis overlay on when the route query carries it', async () => {
      setupMockRoute('/history/events/', {
        overlay: 'cost_basis',
        targetGroupIdentifier: 'group-route',
      });
      mockGetHistoryEventGroupPosition.mockResolvedValue(10);

      const { useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
      });

      await flushPromises();

      expect(mockRouterReplace).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: {
          highlightedGroupIdentifier: 'group-route',
          limit: '10',
          overlay: 'cost_basis',
          page: '2',
        },
      });
    });

    it('should replace with the asset-filter route before loading and preserve the filter after loading', async () => {
      setupMockRoute('/history/events/', {
        asset: 'ETH',
        highlightedNegativeBalanceEvent: '500',
        targetGroupIdentifier: 'group-route',
      });
      mockGetHistoryEventGroupPosition.mockResolvedValue(10);
      mockRouterReplace.mockImplementationOnce(async ({ query }: { query: Record<string, unknown> }) => {
        set(mockRoute, { name: '/history/events/', query });
      });

      const { useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);
      const loading = ref<boolean>(false);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination, undefined, loading);
      });

      await flushPromises();
      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledWith('group-route', { asset: 'ETH' });
      expect(mockRouterReplace).toHaveBeenCalledOnce();

      await runPaginationLoadCycle(loading);
      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledTimes(1);
      expect(get(mockRoute).query).not.toHaveProperty('targetGroupIdentifier');

      expect(mockRouterReplace).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: expect.objectContaining({
          asset: 'ETH',
          highlightedNegativeBalanceEvent: '500',
          page: '2',
        }),
      });
    });

    it('should not trigger navigation when targetGroupIdentifier is missing', async () => {
      setupMockRoute('/history/events/', {
        highlightedNegativeBalanceEvent: '500',
      });

      const { useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
      });

      await flushPromises();

      expect(mockGetHistoryEventGroupPosition).not.toHaveBeenCalled();
    });

    it('should navigate to the transaction page with a group highlight', async () => {
      setupMockRoute('/history/events/', {
        targetGroupIdentifier: 'group-1',
      });

      mockGetHistoryEventGroupPosition.mockResolvedValue(20);

      const { useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
      });

      await flushPromises();

      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledWith('group-1', undefined);
      expect(mockRouterReplace).toHaveBeenCalledWith({
        force: true,
        name: '/history/events/',
        query: { highlightedGroupIdentifier: 'group-1', limit: '10', page: '3' },
      });
    });

    it('should react to route changes with new navigation params', async () => {
      setupMockRoute('/history/events/');
      mockGetHistoryEventGroupPosition.mockResolvedValue(0);

      const { useHistoryEventNavigationConsumer } = await importFresh();
      const pagination = createPagination(10);

      scope.run(() => {
        useHistoryEventNavigationConsumer(pagination);
      });

      await flushPromises();
      expect(mockGetHistoryEventGroupPosition).not.toHaveBeenCalled();

      // Simulate route change with navigation params
      set(mockRoute, {
        name: '/history/events/',
        query: {
          targetGroupIdentifier: 'group-new',
          highlightedNegativeBalanceEvent: '999',
        },
      });

      await flushPromises();

      expect(mockGetHistoryEventGroupPosition).toHaveBeenCalledWith('group-new', undefined);
    });
  });
});
