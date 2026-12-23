import type { AddressAccount } from '@/modules/accounts/blockchain-accounts';
import type { GalleryNft, NftCollectionHolding } from '@/modules/assets/nfts';
import { assert, type BigNumber } from '@rotki/common';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, ref, shallowRef, toValue } from 'vue';

const NFT_SORT_KEYS = ['value', 'name', 'collection'] as const;

export type NftSortKey = (typeof NFT_SORT_KEYS)[number];

/** Numeric, so that #2 comes before #10. */
const collator = new Intl.Collator('en', { numeric: true, sensitivity: 'base' });

/** Compares two names, keeping the missing ones last whatever the direction. */
export function compareNames(a: string | null | undefined, b: string | null | undefined, desc: boolean): number {
  if (!a || !b)
    return Number(!a) - Number(!b);
  return desc ? collator.compare(b, a) : collator.compare(a, b);
}

interface Valued {
  name: string | null;
  value: BigNumber;
}

/** Compares by value, and the ones of equal value by name. */
export function compareValues(a: Valued, b: Valued, desc: boolean): number {
  const byValue = (desc ? b.value.comparedTo(a.value) : a.value.comparedTo(b.value)) ?? 0;
  return byValue === 0 ? compareNames(a.name, b.name, false) : byValue;
}

function compareNfts(a: GalleryNft, b: GalleryNft, sortBy: NftSortKey, desc: boolean): number {
  if (sortBy === 'value')
    return compareValues(a, b, desc);
  if (sortBy === 'collection') {
    return compareNames(a.collection.name, b.collection.name, desc)
      || compareNames(a.name, b.name, false);
  }
  return compareNames(a.name, b.name, desc);
}

interface UseNftGalleryFiltersReturn {
  /** The shown NFTs of the selected accounts, in no order. */
  accountItems: ComputedRef<GalleryNft[]>;
  availableAddresses: ComputedRef<string[]>;
  /** The same NFTs, sorted. */
  items: ComputedRef<GalleryNft[]>;
  modelSelectedAccounts: Ref<AddressAccount[]>;
  modelSortBy: Ref<NftSortKey>;
  modelSortDescending: Ref<boolean>;
  updateSortBy: (value: string) => void;
}

export function useNftGalleryFilters(
  nfts: ComputedRef<GalleryNft[]>,
  holdings: MaybeRefOrGetter<readonly NftCollectionHolding[]>,
): UseNftGalleryFiltersReturn {
  const modelSelectedAccounts = ref<AddressAccount[]>([]);
  const modelSortBy = shallowRef<NftSortKey>('value');
  const modelSortDescending = shallowRef<boolean>(true);

  /** From the holdings, which also count the NFTs past the plan limit, so that an account whose NFTs are all hidden can be picked too. */
  const availableAddresses = computed<string[]>(() => [...new Set(toValue(holdings).map(({ owner }) => owner))]);

  /** Kept apart from the sorting, so that what only needs the NFTs is not redone on a new order. */
  const accountItems = computed<GalleryNft[]>(() => {
    const accounts = new Set(get(modelSelectedAccounts).map(({ address }) => address));
    return accounts.size === 0 ? get(nfts) : get(nfts).filter(({ address }) => accounts.has(address));
  });

  const items = computed<GalleryNft[]>(() => {
    const sortBy = get(modelSortBy);
    const desc = get(modelSortDescending);
    return [...get(accountItems)].sort((a, b) => compareNfts(a, b, sortBy, desc));
  });

  function updateSortBy(value: string): void {
    const sortKey = NFT_SORT_KEYS.find(key => key === value);
    assert(sortKey);
    set(modelSortBy, sortKey);
  }

  return {
    accountItems,
    availableAddresses,
    items,
    modelSelectedAccounts,
    modelSortBy,
    modelSortDescending,
    updateSortBy,
  };
}
