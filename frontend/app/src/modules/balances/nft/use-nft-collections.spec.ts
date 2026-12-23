import type { GalleryNft, NftCollectionHolding } from '@/modules/assets/nfts';
import type { NftSortKey } from '@/modules/balances/nft/use-nft-gallery-filters';
import { bigNumberify } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { get, set } from '@vueuse/shared';
import { describe, expect, it } from 'vitest';
import { type Ref, shallowRef } from 'vue';
import { hiddenValue, useNftCollections } from './use-nft-collections';

const APES = '0xa1';
const PUNKS = '0xb2';
const ITEMS = '0xc3';

function holding(address: string, owner: string, nfts: number, shown: number, value: number, name: string | null = address): NftCollectionHolding {
  return { address, name, nfts, owner, shown, value: bigNumberify(value) };
}

function nft(contract: string, value: number, imageUrl: string | null = 'https://img.example/1.png'): GalleryNft {
  return createMock<GalleryNft>({
    address: '0x1',
    collection: { address: contract, name: contract },
    imageUrl,
    tokenIdentifier: `_nft_${contract}_${value}`,
    value: bigNumberify(value),
  });
}

function setup(holdings: NftCollectionHolding[], nfts: GalleryNft[], accounts: string[] = []): ReturnType<typeof useNftCollections> & {
  desc: Ref<boolean>;
  selected: Ref<string[]>;
  sortBy: Ref<NftSortKey>;
} {
  const sortBy = shallowRef<NftSortKey>('value');
  const desc = shallowRef<boolean>(true);
  const selected = shallowRef<string[]>(accounts);
  return { selected, sortBy, desc, ...useNftCollections(holdings, nfts, selected, sortBy, desc) };
}

describe('useNftCollections', () => {
  describe('with premium, where every NFT is shown', () => {
    const holdings = [
      holding(APES, '0x1', 2, 2, 30),
      holding(PUNKS, '0x1', 1, 1, 60),
      holding(APES, '0x2', 1, 1, 10),
    ];
    const nfts = [nft(APES, 20), nft(APES, 10), nft(PUNKS, 60), nft(APES, 10)];

    it('should sum the collections over the accounts, most valuable first', () => {
      const { collections } = setup(holdings, nfts);
      expect(get(collections).map(({ accounts, address, nfts, shown, value }) => ({ accounts, address, nfts, shown, value: value.toNumber() })))
        .toEqual([
          { accounts: 1, address: PUNKS, nfts: 1, shown: 1, value: 60 },
          { accounts: 2, address: APES, nfts: 3, shown: 3, value: 40 },
        ]);
    });

    it('should give each collection its part of the value', () => {
      const { collections } = setup(holdings, nfts);
      expect(get(collections).map(({ share }) => share)).toEqual([0.6, 0.4]);
    });

    it('should total what is held, with nothing hidden', () => {
      const { totals } = setup(holdings, nfts);
      const { collections, nfts: count, shown, value } = get(totals);
      expect({ collections, nfts: count, shown, value: value.toNumber() }).toEqual({ collections: 2, nfts: 4, shown: 4, value: 100 });
    });

    it('should count only the selected accounts', () => {
      const { collections, selected, totals } = setup(holdings, nfts, ['0x2']);
      expect(get(collections).map(({ address }) => address)).toEqual([APES]);
      expect(get(totals).value.toNumber()).toBe(10);

      set(selected, []);
      expect(get(totals).value.toNumber()).toBe(100);
    });

    it('should cover a collection with its most valuable NFT', () => {
      const { collections } = setup(holdings, nfts);
      expect(get(collections).find(({ address }) => address === APES)?.cover?.value.toNumber()).toBe(20);
    });
  });

  describe('without premium, where the plan shows only the most valuable NFTs', () => {
    const holdings = [
      holding(APES, '0x1', 14, 2, 140),
      holding(PUNKS, '0x1', 1, 1, 500),
      holding(ITEMS, '0x1', 5, 0, 5),
    ];
    const nfts = [nft(PUNKS, 500), nft(APES, 50), nft(APES, 30)];

    it('should still count and value every NFT that is held', () => {
      const { totals } = setup(holdings, nfts);
      const { nfts: count, shown, value } = get(totals);
      expect({ nfts: count, shown, value: value.toNumber() }).toEqual({ nfts: 20, shown: 3, value: 645 });
    });

    it('should tell how many NFTs of a collection are shown', () => {
      const { collections } = setup(holdings, nfts);
      expect(get(collections).map(({ address, nfts, shown }) => [address, shown, nfts]))
        .toEqual([[PUNKS, 1, 1], [APES, 2, 14], [ITEMS, 0, 5]]);
    });

    it('should leave a collection with nothing shown without a cover', () => {
      const { collections } = setup(holdings, nfts);
      expect(get(collections).find(({ address }) => address === ITEMS)?.cover).toBeUndefined();
    });

    it('should value the NFTs of a collection that the plan leaves out', () => {
      const { collections } = setup(holdings, nfts);
      const apes = get(collections).find(({ address }) => address === APES);
      expect(apes && hiddenValue(apes, nfts.filter(({ collection }) => collection.address === APES)).toNumber()).toBe(60);
    });
  });

  it('should show an account with no NFT shown, since all are past the plan limit, with its collections and their value', () => {
    const holdings = [holding(APES, '0x1', 1, 1, 20), holding(PUNKS, '0x2', 3, 0, 90)];
    const shownOfSelected: GalleryNft[] = [];
    const { collections, totals } = setup(holdings, shownOfSelected, ['0x2']);

    expect(get(collections).map(({ address, nfts, shown }) => ({ address, nfts, shown }))).toEqual([{ address: PUNKS, nfts: 3, shown: 0 }]);
    expect(get(totals).nfts).toBe(3);
    expect(hiddenValue(get(totals), shownOfSelected).toNumber()).toBe(90);
  });

  it('should sort by name, keeping the collections without one last', () => {
    const { collections, desc, sortBy } = setup([
      holding(APES, '0x1', 1, 1, 1, null),
      holding(PUNKS, '0x1', 1, 1, 9, 'Punks #10'),
      holding(ITEMS, '0x1', 1, 1, 5, 'Punks #2'),
    ], []);
    set(sortBy, 'name');
    set(desc, false);
    expect(get(collections).map(({ name }) => name)).toEqual(['Punks #2', 'Punks #10', null]);
  });

  it('should give no share when nothing has a price', () => {
    const { collections } = setup([holding(APES, '0x1', 3, 3, 0)], []);
    expect(get(collections)[0].share).toBe(0);
  });

  it('should prefer a cover with an image to a more valuable one without', () => {
    const { collections } = setup([holding(APES, '0x1', 2, 2, 3)], [nft(APES, 2, null), nft(APES, 1)]);
    expect(get(collections)[0].cover?.imageUrl).not.toBeNull();
  });
});
