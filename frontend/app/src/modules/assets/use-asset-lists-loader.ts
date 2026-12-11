import { useIgnoredAssetOperations } from '@/modules/assets/use-ignored-asset-operations';
import { useValuationExclusionOperations } from '@/modules/assets/use-valuation-exclusion-operations';
import { useWhitelistedAssetOperations } from '@/modules/assets/use-whitelisted-asset-operations';

interface UseAssetListsLoaderReturn {
  fetchAssetLists: () => Promise<void>;
}

/**
 * Loads the user's asset lists that decide what the balances show: ignored, whitelisted, and
 * excluded from current valuation.
 *
 * @remarks
 * Settles once every list has arrived or failed; each fetch reports its own failure, so the balances
 * still load without a list that could not be read.
 */
export function useAssetListsLoader(): UseAssetListsLoaderReturn {
  const { fetchIgnoredAssets } = useIgnoredAssetOperations();
  const { fetchWhitelistedAssets } = useWhitelistedAssetOperations();
  const { fetchValuationExcludedAssets } = useValuationExclusionOperations();

  async function fetchAssetLists(): Promise<void> {
    await Promise.allSettled([
      fetchIgnoredAssets(),
      fetchWhitelistedAssets(),
      fetchValuationExcludedAssets(),
    ]);
  }

  return { fetchAssetLists };
}
