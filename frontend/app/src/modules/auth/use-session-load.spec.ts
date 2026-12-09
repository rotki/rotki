import { captureConsoleError } from '@test/utils/capture-console-error';
import { get, set } from '@vueuse/shared';
import flushPromises from 'flush-promises';
import { createPinia, setActivePinia, storeToRefs } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ref } from 'vue';
import { useDataLoader } from '@/modules/auth/use-session-load';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';

const mockOnBalancesLoaded = vi.fn();
const mockFetchCached = vi.fn();
const mockRefreshFromChain = vi.fn();
const mockFetchIgnoredAssets = vi.fn();
const mockFetchWhitelistedAssets = vi.fn();
const mockFetchNetValue = vi.fn();
const mockRefreshPrices = vi.fn();
const mockSeedFromHistoric = vi.fn();
const mockFetchTags = vi.fn();
const mockFetchAllLocations = vi.fn();
const mockRefreshLocationTree = vi.fn();
const mockGetSupportedExchanges = vi.fn();
const mockExchangeConnectors = ref<unknown[]>([]);
const mockArmAccountLoad = vi.fn();
const mockReleaseAccountLoad = vi.fn();
const mockShouldFetchData = ref<boolean>(true);

vi.mock('@/modules/accounts/use-account-load-state', () => ({
  useAccountLoadState: vi.fn(() => ({
    arm: mockArmAccountLoad,
    release: mockReleaseAccountLoad,
  })),
}));

vi.mock('@/modules/session/use-scheduler-state', () => ({
  useSchedulerState: vi.fn(() => ({
    onBalancesLoaded: mockOnBalancesLoaded,
  })),
}));

vi.mock('@/modules/balances/use-balance-fetching', () => ({
  useBalanceFetching: vi.fn(() => ({
    fetchCached: mockFetchCached,
    refreshFromChain: mockRefreshFromChain,
  })),
}));

vi.mock('@/modules/assets/prices/use-price-seed', () => ({
  usePriceSeed: vi.fn(() => ({
    seedFromHistoric: mockSeedFromHistoric,
  })),
}));

vi.mock('@/modules/assets/use-ignored-asset-operations', () => ({
  useIgnoredAssetOperations: vi.fn(() => ({
    fetchIgnoredAssets: mockFetchIgnoredAssets,
  })),
}));

vi.mock('@/modules/assets/use-whitelisted-asset-operations', () => ({
  useWhitelistedAssetOperations: vi.fn(() => ({
    fetchWhitelistedAssets: mockFetchWhitelistedAssets,
  })),
}));

vi.mock('@/modules/statistics/use-statistics-data-fetching', () => ({
  useStatisticsDataFetching: vi.fn(() => ({
    fetchNetValue: mockFetchNetValue,
  })),
}));

vi.mock('@/modules/assets/prices/use-price-refresh', () => ({
  usePriceRefresh: vi.fn(() => ({
    refreshPrices: mockRefreshPrices,
  })),
}));

vi.mock('@/modules/tags/use-tag-operations', () => ({
  useTagOperations: vi.fn(() => ({
    fetchTags: mockFetchTags,
  })),
}));

vi.mock('@/modules/history/api/use-history-api', () => ({
  useHistoryApi: vi.fn(() => ({
    fetchAllLocations: mockFetchAllLocations,
  })),
}));

vi.mock('@/modules/locations/use-location-tree', () => ({
  useLocationTree: vi.fn(() => ({
    refreshLocationTree: mockRefreshLocationTree,
  })),
}));

vi.mock('@/modules/balances/api/use-exchange-api', () => ({
  useExchangeApi: vi.fn(() => ({
    getSupportedExchanges: mockGetSupportedExchanges,
  })),
}));

vi.mock('@/modules/core/common/use-location-store', () => ({
  useLocationStore: vi.fn(() => ({
    allLocations: ref({}),
    exchangeConnectors: mockExchangeConnectors,
  })),
}));

vi.mock('@/modules/auth/use-session-auth-store', () => ({
  useSessionAuthStore: vi.fn(() => ({
    shouldFetchData: mockShouldFetchData,
  })),
}));

vi.mock('@/modules/core/common/logging/logging', () => ({
  logger: {
    info: vi.fn(),
  },
}));

describe('composables::session::load', () => {
  beforeEach(() => {
    const pinia = createPinia();
    setActivePinia(pinia);

    set(mockShouldFetchData, true);

    mockFetchCached.mockResolvedValue(undefined);
    mockRefreshFromChain.mockResolvedValue(undefined);
    mockFetchIgnoredAssets.mockResolvedValue(undefined);
    mockFetchWhitelistedAssets.mockResolvedValue(undefined);
    mockFetchNetValue.mockResolvedValue(undefined);
    mockRefreshPrices.mockResolvedValue(undefined);
    mockSeedFromHistoric.mockResolvedValue(undefined);
    mockFetchTags.mockResolvedValue(undefined);
    mockFetchAllLocations.mockResolvedValue({ locations: {} });
    mockRefreshLocationTree.mockResolvedValue(undefined);
    mockGetSupportedExchanges.mockResolvedValue([]);
    set(mockExchangeConnectors, []);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.clearAllMocks();
  });

  describe('load', () => {
    it('should load the location tree, the location details and the exchange connectors', async () => {
      const connectors = [{ location: 'kraken', name: 'Kraken' }];
      mockGetSupportedExchanges.mockResolvedValue(connectors);

      useDataLoader().load();
      await flushPromises();

      expect(mockRefreshLocationTree).toHaveBeenCalledOnce();
      expect(mockFetchAllLocations).toHaveBeenCalledOnce();
      expect(get(mockExchangeConnectors)).toEqual(connectors);
    });

    it('should call onBalancesLoaded after refreshData completes', async () => {
      const { load } = useDataLoader();

      load();
      await flushPromises();

      expect(mockOnBalancesLoaded).toHaveBeenCalledTimes(1);
    });

    it('should call onBalancesLoaded after all data fetching completes', async () => {
      const { load } = useDataLoader();

      load();
      await flushPromises();

      // Verify data fetching happened before onBalancesLoaded
      expect(mockFetchCached).toHaveBeenCalled();
      expect(mockFetchIgnoredAssets).toHaveBeenCalled();
      expect(mockFetchWhitelistedAssets).toHaveBeenCalled();
      expect(mockFetchNetValue).toHaveBeenCalled();
      expect(mockSeedFromHistoric).toHaveBeenCalled();
      expect(mockRefreshPrices).toHaveBeenCalled();
      expect(mockRefreshFromChain).toHaveBeenCalled();
      expect(mockOnBalancesLoaded).toHaveBeenCalled();

      const seedOrder = mockSeedFromHistoric.mock.invocationCallOrder[0];
      const refreshOrder = mockRefreshPrices.mock.invocationCallOrder[0];
      const chainOrder = mockRefreshFromChain.mock.invocationCallOrder[0];
      expect(seedOrder).toBeLessThan(refreshOrder);
      expect(seedOrder).toBeLessThan(chainOrder);
    });

    it('should not fetch the balances until the ignored assets have arrived', async () => {
      let resolveIgnoredAssets: () => void = (): void => {};
      mockFetchIgnoredAssets.mockReturnValue(new Promise<void>((resolve) => {
        resolveIgnoredAssets = (): void => {
          resolve();
        };
      }));

      const { load } = useDataLoader();

      load();
      await flushPromises();

      expect(mockFetchCached).not.toHaveBeenCalled();

      resolveIgnoredAssets();
      await flushPromises();

      expect(mockFetchCached).toHaveBeenCalled();
      expect(mockOnBalancesLoaded).toHaveBeenCalledTimes(1);
    });

    it('should still fetch the balances when the ignored assets fetch fails', async () => {
      mockFetchIgnoredAssets.mockRejectedValue(new Error('Fetch failed'));

      const { load } = useDataLoader();

      load();
      await flushPromises();

      expect(mockFetchCached).toHaveBeenCalled();
      expect(mockOnBalancesLoaded).toHaveBeenCalledTimes(1);
    });

    it('should not call onBalancesLoaded when shouldFetchData is false', async () => {
      set(mockShouldFetchData, false);

      const { load } = useDataLoader();

      load();
      await flushPromises();

      expect(mockOnBalancesLoaded).not.toHaveBeenCalled();
    });

    it('should arm the account gate before the load yields, not once the read is reached', async () => {
      const { load } = useDataLoader();

      load();

      // Asserting without a flushPromises is the point: awaiting first would pass either way.
      expect(mockArmAccountLoad).toHaveBeenCalledTimes(1);
      expect(mockArmAccountLoad.mock.invocationCallOrder[0])
        .toBeLessThan(mockFetchIgnoredAssets.mock.invocationCallOrder[0]);
    });

    it('should not arm the account gate when there is nothing to fetch', async () => {
      set(mockShouldFetchData, false);

      const { load } = useDataLoader();

      load();
      await flushPromises();

      expect(mockArmAccountLoad).not.toHaveBeenCalled();
    });

    it('should release the account gate when the balance read throws before it starts', async () => {
      const reported = captureConsoleError();
      mockFetchNetValue.mockImplementation(() => {
        throw new Error('Fetch failed');
      });

      const { load } = useDataLoader();

      load();
      await flushPromises();

      expect(mockReleaseAccountLoad).toHaveBeenCalledTimes(1);
      expect(mockSeedFromHistoric).not.toHaveBeenCalled();
      expect(reported).toHaveBeenCalledWith(new Error('Fetch failed'));
    });

    it('should call onBalancesLoaded even if some fetches fail', async () => {
      mockFetchCached.mockRejectedValue(new Error('Fetch failed'));

      const { load } = useDataLoader();

      load();
      await flushPromises();

      // onBalancesLoaded should still be called because Promise.allSettled is used
      expect(mockOnBalancesLoaded).toHaveBeenCalledTimes(1);
    });
  });

  describe('first load latch', () => {
    it('should settle only once both the chain query and the price refresh have finished', async () => {
      let finishChains: () => void = (): void => {};
      mockRefreshFromChain.mockReturnValue(new Promise<void>((resolve) => {
        finishChains = resolve;
      }));
      const { firstLoadSettled } = storeToRefs(useBalanceRefreshState());

      useDataLoader().load();
      await flushPromises();

      expect(mockRefreshPrices).toHaveBeenCalled();
      expect(get(firstLoadSettled)).toBe(false);

      finishChains();
      await flushPromises();

      expect(get(firstLoadSettled)).toBe(true);
    });

    it('should settle when the chain query fails', async () => {
      mockRefreshFromChain.mockRejectedValue(new Error('Refresh failed'));
      const { firstLoadSettled } = storeToRefs(useBalanceRefreshState());

      useDataLoader().load();
      await flushPromises();

      expect(get(firstLoadSettled)).toBe(true);
    });

    it('should settle at once for a restored session that fetches nothing', () => {
      set(mockShouldFetchData, false);
      const { firstLoadSettled } = storeToRefs(useBalanceRefreshState());

      useDataLoader().load();

      expect(get(firstLoadSettled)).toBe(true);
      expect(mockRefreshFromChain).not.toHaveBeenCalled();
    });
  });

  describe('cached load latch', () => {
    it('should settle only once every source has been read from the database', async () => {
      let finishCached: (complete: boolean) => void = (): void => {};
      mockFetchCached.mockReturnValue(new Promise<boolean>((resolve) => {
        finishCached = resolve;
      }));
      const { cachedLoadSettled } = storeToRefs(useBalanceRefreshState());

      useDataLoader().load();
      await flushPromises();

      expect(get(cachedLoadSettled)).toBe(false);

      finishCached(false);
      await flushPromises();

      expect(get(cachedLoadSettled)).toBe(true);
    });

    it('should settle when the cached read fails', async () => {
      mockFetchCached.mockRejectedValue(new Error('Fetch failed'));
      const { cachedLoadSettled } = storeToRefs(useBalanceRefreshState());

      useDataLoader().load();
      await flushPromises();

      expect(get(cachedLoadSettled)).toBe(true);
    });

    it('should settle at once for a restored session that fetches nothing', () => {
      set(mockShouldFetchData, false);
      const { cachedLoadSettled } = storeToRefs(useBalanceRefreshState());

      useDataLoader().load();

      expect(get(cachedLoadSettled)).toBe(true);
    });

    it('should pass on that the cached total is complete', async () => {
      mockFetchCached.mockResolvedValue(true);
      const { cachedLoadComplete } = storeToRefs(useBalanceRefreshState());

      useDataLoader().load();
      await flushPromises();

      expect(get(cachedLoadComplete)).toBe(true);
    });

    it('should treat a failed cached read as incomplete', async () => {
      mockFetchCached.mockRejectedValue(new Error('Fetch failed'));
      const { cachedLoadComplete } = storeToRefs(useBalanceRefreshState());

      useDataLoader().load();
      await flushPromises();

      expect(get(cachedLoadComplete)).toBe(false);
    });
  });
});
