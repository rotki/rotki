import { get, set } from '@vueuse/shared';
import { acceptHMRUpdate, defineStore } from 'pinia';
import { computed, type ComputedRef, type MaybeRefOrGetter, ref, shallowRef, toValue, watch } from 'vue';
import { useAssetIconApi } from '@/modules/assets/api/use-asset-icon-api';
import { isNft } from '@/modules/assets/nft-utils';
import { isBlockchain } from '@/modules/core/common/chains';

interface CachedAssetResult {
  exists: boolean;
  timestamp: number;
}

export const useAssetsStore = defineStore('assets', () => {
  const ignoredAssets = shallowRef<string[]>([]);
  const whitelistedAssets = shallowRef<string[]>([]);
  const valuationExcludedAssets = shallowRef<string[]>([]);
  const lastRefreshedAssetIcon = ref<number>(0);
  const assetExistsCache = shallowRef<Map<string, CachedAssetResult>>(new Map());
  const pendingIconRequests = shallowRef<Map<string, Promise<boolean>>>(new Map());

  const { assetImageUrl } = useAssetIconApi();

  /**
   * The ignored assets as a set, rebuilt only when the list changes.
   *
   * @remarks
   * Balance aggregation asks once per asset on every pass, and the list holds the whole spam list,
   * thousands of entries, so every membership check goes through this set rather than the list.
   */
  const ignoredAssetSet = computed<Set<string>>(() => new Set(get(ignoredAssets)));

  /** The whitelisted assets as a set, for the same reason as {@link ignoredAssetSet}. */
  const whitelistedAssetSet = computed<Set<string>>(() => new Set(get(whitelistedAssets)));

  /** The assets excluded from current valuation as a set, for the same reason as {@link ignoredAssetSet}. */
  const valuationExcludedAssetSet = computed<Set<string>>(() => new Set(get(valuationExcludedAssets)));
  const valuationExcludedNfts = computed<string[]>((previous) => {
    const nfts = get(valuationExcludedAssets).filter(isNft);
    return previous?.length === nfts.length && nfts.every((asset, index) => previous[index] === asset) ? previous : nfts;
  });

  /** The NFT module's identifiers of the NFTs that the user ignored or excluded from valuation. */
  const hiddenNfts = computed<Set<string>>(() => new Set([...get(ignoredAssets).filter(isNft), ...get(valuationExcludedNfts)]));

  function isAssetIgnored(asset: string): boolean {
    return get(ignoredAssetSet).has(asset);
  }

  function isAssetExcludedFromValuation(asset: string): boolean {
    return get(valuationExcludedAssetSet).has(asset);
  }

  /**
   * Whether the current balances leave the asset out: it is ignored, or excluded from valuation.
   *
   * @remarks
   * Current balances include those derived from history, since they are valued at current prices.
   * Past balances, history events and accounting keep an excluded asset, so they read
   * {@link isAssetIgnored} alone.
   */
  function isAssetHiddenFromBalances(asset: string): boolean {
    return isAssetIgnored(asset) || isAssetExcludedFromValuation(asset);
  }

  function addIgnoredAsset(asset: string): void {
    if (!isAssetIgnored(asset))
      set(ignoredAssets, [...get(ignoredAssets), asset]);
  }

  function isAssetWhitelisted(asset: string): boolean {
    return get(whitelistedAssetSet).has(asset);
  }

  function setLastRefreshedAssetIcon(): void {
    set(lastRefreshedAssetIcon, Date.now());
  }

  function clearIconCache(): void {
    get(assetExistsCache).clear();
    get(pendingIconRequests).clear();
  }

  function getAssetIconUrl(identifier: string): string {
    const id = isBlockchain(identifier) ? identifier.toUpperCase() : identifier;
    return assetImageUrl(id, get(lastRefreshedAssetIcon));
  }

  function useIsAssetIgnored(asset: MaybeRefOrGetter<string>): ComputedRef<boolean> {
    return computed<boolean>(() => isAssetIgnored(toValue(asset)));
  }

  function useIsAssetWhitelisted(asset: MaybeRefOrGetter<string>): ComputedRef<boolean> {
    return computed<boolean>(() => isAssetWhitelisted(toValue(asset)));
  }

  watch(lastRefreshedAssetIcon, () => {
    clearIconCache();
  });

  return {
    addIgnoredAsset,
    assetExistsCache,
    clearIconCache,
    getAssetIconUrl,
    hiddenNfts,
    ignoredAssets,
    isAssetExcludedFromValuation,
    isAssetHiddenFromBalances,
    isAssetIgnored,
    isAssetWhitelisted,
    lastRefreshedAssetIcon,
    pendingIconRequests,
    setLastRefreshedAssetIcon,
    useIsAssetIgnored,
    useIsAssetWhitelisted,
    valuationExcludedAssets,
    valuationExcludedNfts,
    whitelistedAssets,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(useAssetsStore, import.meta.hot));
