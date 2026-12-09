import { Blockchain } from '@rotki/common';
import { startPromise } from '@shared/utils';
import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { useAccountLoadState } from '@/modules/accounts/use-account-load-state';
import { usePriceRefresh } from '@/modules/assets/prices/use-price-refresh';
import { usePriceSeed } from '@/modules/assets/prices/use-price-seed';
import { useIgnoredAssetOperations } from '@/modules/assets/use-ignored-asset-operations';
import { useWhitelistedAssetOperations } from '@/modules/assets/use-whitelisted-asset-operations';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import { chainBalancesActivity } from '@/modules/balances/balances.activity';
import { useBalanceFetching } from '@/modules/balances/use-balance-fetching';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import { logger } from '@/modules/core/common/logging/logging';
import { sigilBus } from '@/modules/core/sigil/event-bus';
import { useLocationDataLoader } from '@/modules/locations/use-location-data-loader';
import { useSchedulerState } from '@/modules/session/use-scheduler-state';
import { useStatisticsDataFetching } from '@/modules/statistics/use-statistics-data-fetching';
import { useTagOperations } from '@/modules/tags/use-tag-operations';
import { useTaskOrchestrator } from '@/modules/task-center/use-task-orchestrator';

const isAutoFetchDisabled = import.meta.env.VITE_NO_AUTO_FETCH === 'true';

interface UseDataLoaderReturn { load: () => void }

export function useDataLoader(): UseDataLoaderReturn {
  const { shouldFetchData } = storeToRefs(useSessionAuthStore());
  const { fetchTags } = useTagOperations();
  const { fetchIgnoredAssets } = useIgnoredAssetOperations();
  const { fetchWhitelistedAssets } = useWhitelistedAssetOperations();
  const { fetchNetValue } = useStatisticsDataFetching();
  const { loadLocations } = useLocationDataLoader();
  const { fetchCached, refreshFromChain } = useBalanceFetching();
  const { refreshPrices } = usePriceRefresh();
  const { seedFromHistoric } = usePriceSeed();
  const { markCompleted } = useTaskOrchestrator();
  const { arm: armAccountLoad, release: releaseAccountLoad } = useAccountLoadState();
  const { settleCachedLoad, settleFirstLoad } = useBalanceRefreshState();

  /**
   * Nothing is fetched on this path: the balances are already in the DB and were restored with the
   * session. The ledger has to be told so, or every reader would treat a restored session as
   * "never loaded" and show a loading screen over data that is right there.
   */
  const markRestored = (): void => {
    markCompleted(chainBalancesActivity.kind, ...chainBalancesActivity.partsOf({ chain: Blockchain.ETH }));
    markCompleted(chainBalancesActivity.kind, ...chainBalancesActivity.partsOf({ chain: Blockchain.BTC }));
    settleCachedLoad();
    settleFirstLoad();
  };

  /** Settles the first-load latch once the chain query and the price refresh have both finished. */
  const refreshFromNetwork = async (): Promise<void> => {
    await Promise.allSettled([refreshPrices(), refreshFromChain()]);
    settleFirstLoad();
  };

  const { onBalancesLoaded } = useSchedulerState();

  const refreshData = async (): Promise<void> => {
    logger.info('Refreshing data');

    await Promise.allSettled([
      fetchIgnoredAssets(),
      fetchWhitelistedAssets(),
    ]);
    let cacheComplete = false;
    try {
      const [cached] = await Promise.allSettled([
        fetchCached(),
        fetchNetValue(),
      ]);
      cacheComplete = cached.status === 'fulfilled' && cached.value;
    }
    finally {
      releaseAccountLoad();
      settleCachedLoad(cacheComplete);
    }
    await seedFromHistoric();
    startPromise(refreshFromNetwork());
    onBalancesLoaded();
    sigilBus.emit('balances:loaded');
  };

  const load = (): void => {
    startPromise(fetchTags());
    loadLocations();

    if (isAutoFetchDisabled) {
      logger.warn('Auto-fetch disabled by VITE_NO_AUTO_FETCH');
      markRestored();
    }
    else if (get(shouldFetchData)) {
      armAccountLoad();
      startPromise(refreshData());
    }
    else {
      markRestored();
    }
  };

  return {
    load,
  };
}
