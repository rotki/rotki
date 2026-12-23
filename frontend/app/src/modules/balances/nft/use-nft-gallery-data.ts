import type { GalleryNft, Nft, NftCollectionHolding, Nfts } from '@/modules/assets/nfts';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, readonly, type Ref, shallowReadonly, shallowRef, watch } from 'vue';
import { useNfts } from '@/modules/assets/use-asset-nft';
import { useSetting } from '@/modules/settings/use-setting';

interface UseNftGalleryDataReturn {
  /** What each account holds of each collection, also past the plan limit. */
  collections: Readonly<Ref<NftCollectionHolding[]>>;
  error: Readonly<Ref<string>>;
  fetchNfts: (ignoreCache?: boolean) => Promise<void>;
  limit: Readonly<Ref<number>>;
  loading: Readonly<Ref<boolean>>;
  nfts: ComputedRef<GalleryNft[]>;
  perAccount: Readonly<Ref<Nfts | null>>;
  total: Readonly<Ref<number>>;
}

export function useNftGalleryData(): UseNftGalleryDataReturn {
  const total = shallowRef<number>(0);
  const limit = shallowRef<number>(0);
  const error = shallowRef<string>('');
  const loading = shallowRef<boolean>(true);
  const perAccount = shallowRef<Nfts | null>(null);
  const collections = shallowRef<NftCollectionHolding[]>([]);

  /** Whether the user changed what may load during a fetch, which may have missed the change. */
  let changedWhileLoading = false;

  const { fetchNfts: nftFetch } = useNfts();

  const nfts = computed<GalleryNft[]>(() => {
    const addresses: Nfts | null = get(perAccount);
    if (!addresses)
      return [];

    // the backend prices each NFT as the balances do, manual prices included, and values the collections at the same prices
    const allNfts: GalleryNft[] = [];
    for (const address in addresses) {
      const addressNfts: Nft[] = addresses[address];
      for (const nft of addressNfts)
        allNfts.push({ ...nft, address, value: nft.price.multipliedBy(nft.amount) });
    }
    return allNfts;
  });

  async function fetchNfts(ignoreCache = false): Promise<void> {
    set(loading, true);
    changedWhileLoading = false;
    const { message, result } = await nftFetch(ignoreCache);
    if (result) {
      set(total, result.entriesFound);
      set(limit, result.entriesLimit);
      set(perAccount, result.addresses);
      set(collections, result.collections);
      set(error, '');
    }
    else {
      set(error, message);
    }

    if (changedWhileLoading && hasBlockedNfts())
      return fetchNfts();

    set(loading, false);
  }

  function hasBlockedNfts(): boolean {
    return get(nfts).some(({ blockedDomain }) => !!blockedDomain);
  }

  watch([useSetting('nftMediaPolicy'), useSetting('nftMediaWhitelist')], async () => {
    if (get(loading))
      changedWhileLoading = true;
    else if (hasBlockedNfts())
      await fetchNfts();
  });

  return {
    collections: shallowReadonly(collections),
    error: readonly(error),
    fetchNfts,
    limit: readonly(limit),
    loading: readonly(loading),
    nfts,
    perAccount: shallowReadonly(perAccount),
    total: readonly(total),
  };
}
