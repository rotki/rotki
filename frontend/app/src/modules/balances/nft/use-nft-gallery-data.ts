import type { GalleryNft, Nft, NftCollectionHolding, Nfts } from '@/modules/assets/nfts';
import type { NftPrice } from '@/modules/assets/prices/price-types';
import { get, set } from '@vueuse/shared';
import { keyBy } from 'es-toolkit';
import { computed, type ComputedRef, type DeepReadonly, readonly, type Ref, ref, shallowReadonly, shallowRef, watch } from 'vue';
import { useAssetPricesApi } from '@/modules/assets/api/use-asset-prices-api';
import { useNfts } from '@/modules/assets/use-asset-nft';
import { useSetting } from '@/modules/settings/use-setting';

interface UseNftGalleryDataReturn {
  /** What each account holds of each collection, also past the plan limit. */
  collections: Readonly<Ref<NftCollectionHolding[]>>;
  error: Readonly<Ref<string>>;
  fetchNfts: (ignoreCache?: boolean) => Promise<void>;
  fetchPrices: () => Promise<void>;
  limit: Readonly<Ref<number>>;
  loading: Readonly<Ref<boolean>>;
  nfts: ComputedRef<GalleryNft[]>;
  perAccount: Readonly<Ref<Nfts | null>>;
  priceError: Readonly<Ref<string>>;
  prices: DeepReadonly<Ref<Record<string, NftPrice>>>;
  total: Readonly<Ref<number>>;
}

export function useNftGalleryData(): UseNftGalleryDataReturn {
  const prices = ref<Record<string, NftPrice>>({});
  const priceError = shallowRef<string>('');
  const total = shallowRef<number>(0);
  const limit = shallowRef<number>(0);
  const error = shallowRef<string>('');
  const loading = shallowRef<boolean>(true);
  const perAccount = shallowRef<Nfts | null>(null);
  const collections = shallowRef<NftCollectionHolding[]>([]);

  /** Whether the user changed what may load during a fetch, which may have missed the change. */
  let changedWhileLoading = false;

  const { fetchNfts: nftFetch } = useNfts();
  const { fetchNftsPrices } = useAssetPricesApi();

  const nfts = computed<GalleryNft[]>(() => {
    const addresses: Nfts | null = get(perAccount);
    const value = get(prices);
    if (!addresses)
      return [];

    const allNfts: GalleryNft[] = [];
    for (const address in addresses) {
      const addressNfts: Nft[] = addresses[address];
      for (const nft of addressNfts) {
        const price = value[nft.tokenIdentifier];

        if (price?.manuallyInput) {
          const { priceAsset, priceInAsset, price: priceVal } = price;
          allNfts.push({ ...nft, address, priceAsset, priceInAsset, price: priceVal, value: priceVal.multipliedBy(nft.amount) });
        }
        else {
          allNfts.push({ ...nft, address, value: nft.price.multipliedBy(nft.amount) });
        }
      }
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

  async function fetchPrices(): Promise<void> {
    try {
      const data = await fetchNftsPrices();
      set(prices, keyBy(data, item => item.asset));
    }
    catch (error_: any) {
      set(priceError, error_.message);
    }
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
    fetchPrices,
    limit: readonly(limit),
    loading: readonly(loading),
    nfts,
    perAccount: shallowReadonly(perAccount),
    priceError: readonly(priceError),
    prices: readonly(prices),
    total: readonly(total),
  };
}
