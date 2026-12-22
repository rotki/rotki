import type { GalleryNft, NftCollectionHolding } from '@/modules/assets/nfts';
import { BigNumber, Zero } from '@rotki/common';
import { get } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, toValue } from 'vue';
import { useI18n } from 'vue-i18n';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import { compareNames, compareValues, type NftSortKey } from '@/modules/balances/nft/use-nft-gallery-filters';
import { sum } from '@/modules/core/common/display/balances';
import { truncateAddress } from '@/modules/core/common/display/truncate';

export interface NftCollectionSummary {
  /** The contract of the collection. */
  address: string;
  name: string | null;
  /** How many NFTs the selected accounts hold, also past the plan limit. */
  nfts: number;
  /** How many of them the plan shows. */
  shown: number;
  /** The price times the amount of all its NFTs, in the main currency. */
  value: BigNumber;
  /** The part of the value of all NFTs, from 0 to 1. */
  share: number;
  /** How many of the selected accounts hold some of it. */
  accounts: number;
  /** Its most valuable NFT that the plan shows, for the cover. */
  cover: GalleryNft | undefined;
}

export interface NftCollectionTotals {
  collections: number;
  nfts: number;
  shown: number;
  value: BigNumber;
}

interface UseNftCollectionsReturn {
  collections: ComputedRef<NftCollectionSummary[]>;
  totals: ComputedRef<NftCollectionTotals>;
}

function compareCollections(a: NftCollectionSummary, b: NftCollectionSummary, sortBy: NftSortKey, desc: boolean): number {
  if (sortBy === 'value')
    return compareValues(a, b, desc);
  const byName = compareNames(a.name, b.name, desc);
  return byName === 0 ? a.address.localeCompare(b.address) : byName;
}

/** The cover of each collection: one with an image first, then the most valuable. */
function pickCovers(nfts: GalleryNft[]): Map<string, GalleryNft> {
  const covers = new Map<string, GalleryNft>();
  for (const nft of nfts) {
    const cover = covers.get(nft.collection.address);
    const better = !cover || (!!nft.imageUrl === !!cover.imageUrl ? nft.value.gt(cover.value) : !!nft.imageUrl);
    if (better)
      covers.set(nft.collection.address, nft);
  }
  return covers;
}

function groupHoldings(holdings: NftCollectionHolding[], covers: Map<string, GalleryNft>): Map<string, NftCollectionSummary> {
  const groups = new Map<string, NftCollectionSummary>();
  for (const holding of holdings) {
    const group = groups.get(holding.address);
    if (!group) {
      groups.set(holding.address, {
        accounts: 1,
        address: holding.address,
        cover: covers.get(holding.address),
        name: holding.name,
        nfts: holding.nfts,
        share: 0,
        shown: holding.shown,
        value: holding.value,
      });
      continue;
    }
    group.accounts += 1;
    group.name ??= holding.name;
    group.nfts += holding.nfts;
    group.shown += holding.shown;
    group.value = group.value.plus(holding.value);
  }
  return groups;
}

/**
 * Groups what the accounts hold by collection. The holdings count the NFTs past the plan limit,
 * the NFTs are only the shown ones and give the covers.
 */
export function useNftCollections(
  holdings: MaybeRefOrGetter<NftCollectionHolding[]>,
  /** The shown NFTs of the selected accounts. */
  nfts: MaybeRefOrGetter<GalleryNft[]>,
  /** The selected accounts, or all if empty. */
  accounts: MaybeRefOrGetter<string[]>,
  sortBy: MaybeRefOrGetter<NftSortKey>,
  sortDescending: MaybeRefOrGetter<boolean>,
): UseNftCollectionsReturn {
  const selectedHoldings = computed<NftCollectionHolding[]>(() => {
    const selected = new Set(toValue(accounts));
    const all = toValue(holdings);
    return selected.size === 0 ? all : all.filter(({ owner }) => selected.has(owner));
  });

  const totals = computed<NftCollectionTotals>(() => {
    const held = get(selectedHoldings);
    return {
      collections: new Set(held.map(({ address }) => address)).size,
      nfts: held.reduce((sum, { nfts }) => sum + nfts, 0),
      shown: held.reduce((sum, { shown }) => sum + shown, 0),
      value: sum(held),
    };
  });

  /** Apart from the sorting, so that a new order moves the tiles instead of rebuilding them. */
  const groups = computed<NftCollectionSummary[]>(() => {
    const total = get(totals).value;
    return Array.from(groupHoldings(get(selectedHoldings), pickCovers(toValue(nfts))).values(), (group) => {
      group.share = total.gt(0) ? group.value.div(total).toNumber() : 0;
      return group;
    });
  });

  const collections = computed<NftCollectionSummary[]>(() => {
    const key = toValue(sortBy);
    const desc = toValue(sortDescending);
    return [...get(groups)].sort((a, b) => compareCollections(a, b, key, desc));
  });

  return {
    collections,
    totals,
  };
}

/** The value of the NFTs, of a collection or of all, that the plan does not show. */
export function hiddenValue(held: { value: BigNumber }, shownNfts: GalleryNft[]): BigNumber {
  return BigNumber.max(held.value.minus(sum(shownNfts)), Zero);
}

interface UseNftCollectionTextReturn {
  /** How many NFTs, and in how many accounts when more than one holds the collection. */
  heldText: ComputedRef<string>;
  /** The name, or the contract when the collection has none. */
  label: ComputedRef<string>;
}

export function useNftCollectionText(collection: MaybeRefOrGetter<NftCollectionSummary>): UseNftCollectionTextReturn {
  const { t } = useI18n({ useScope: 'global' });
  const { formatCount } = useCountFormatter();

  const heldText = computed<string>(() => {
    const { accounts, nfts } = toValue(collection);
    const nftsText = t('nft_gallery.collection.nfts', { count: formatCount(nfts) }, nfts);
    if (accounts < 2)
      return nftsText;
    return t('nft_gallery.collection.held', {
      accounts: t('nft_gallery.collection.accounts', { count: accounts }, accounts),
      nfts: nftsText,
    });
  });

  const label = computed<string>(() => {
    const { address, name } = toValue(collection);
    // an empty name is no name either
    if (name)
      return name;
    return truncateAddress(address, 6);
  });

  return { heldText, label };
}
