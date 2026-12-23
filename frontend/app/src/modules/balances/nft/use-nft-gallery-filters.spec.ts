import type { AddressAccount } from '@/modules/accounts/blockchain-accounts';
import type { GalleryNft, NftCollectionHolding } from '@/modules/assets/nfts';
import { bigNumberify } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { get, set } from '@vueuse/shared';
import { beforeEach, describe, expect, it } from 'vitest';
import { computed, type ComputedRef } from 'vue';
import { createAccount } from '@/modules/accounts/create-account';
import { compareNames, useNftGalleryFilters } from './use-nft-gallery-filters';

function nft(overrides: { address?: string; name?: string | null; value?: number; contract?: string; collection?: string | null }): GalleryNft {
  return createMock<GalleryNft>({
    address: overrides.address ?? '0xabc',
    collection: { address: overrides.contract ?? '0xc1', name: overrides.collection === undefined ? 'Punks' : overrides.collection },
    name: overrides.name === undefined ? 'NFT' : overrides.name,
    value: bigNumberify(overrides.value ?? 1),
  });
}

function holding(owner: string, address: string, shown: number): NftCollectionHolding {
  return { address, name: null, nfts: 2, owner, shown, value: bigNumberify(1) };
}

function account(address: string): AddressAccount {
  return createAccount({ address, label: null, tags: null }, 'eth');
}

describe('useNftGalleryFilters', () => {
  let nfts: ComputedRef<GalleryNft[]>;
  let list: GalleryNft[];

  beforeEach(() => {
    list = [];
    nfts = computed<GalleryNft[]>(() => list);
  });

  it('should offer each account that holds NFTs once, also one with no NFT shown since all are past the plan limit', () => {
    list = [nft({ address: '0x1' })];
    const { availableAddresses } = useNftGalleryFilters(nfts, [
      holding('0x1', '0xc1', 1),
      holding('0x1', '0xc2', 0),
      holding('0x2', '0xc1', 0),
    ]);
    expect(get(availableAddresses)).toEqual(['0x1', '0x2']);
  });

  it('should offer no accounts before the NFTs load', () => {
    const { availableAddresses } = useNftGalleryFilters(nfts, []);
    expect(get(availableAddresses)).toEqual([]);
  });

  it('should sort by value, the most valuable first, by default', () => {
    list = [nft({ name: 'a', value: 1 }), nft({ name: 'b', value: 9 }), nft({ name: 'c', value: 3 })];
    const { items } = useNftGalleryFilters(nfts, []);
    expect(get(items).map(n => n.name)).toEqual(['b', 'c', 'a']);
  });

  it('should sort names by their numbers, keeping the ones without a name last', () => {
    list = [nft({ name: 'Ape #10' }), nft({ name: null }), nft({ name: 'Ape #2' })];
    const { items, modelSortBy, modelSortDescending } = useNftGalleryFilters(nfts, []);
    set(modelSortBy, 'name');
    set(modelSortDescending, false);
    expect(get(items).map(n => n.name)).toEqual(['Ape #2', 'Ape #10', null]);

    set(modelSortDescending, true);
    expect(get(items).map(n => n.name)).toEqual(['Ape #10', 'Ape #2', null]);
  });

  it('should sort by collection, then by name', () => {
    list = [nft({ name: 'b', collection: 'Punks' }), nft({ name: 'z', collection: 'Apes' }), nft({ name: 'a', collection: 'Punks' })];
    const { items, modelSortBy, modelSortDescending } = useNftGalleryFilters(nfts, []);
    set(modelSortBy, 'collection');
    set(modelSortDescending, false);
    expect(get(items).map(n => n.name)).toEqual(['z', 'a', 'b']);
  });

  it('should filter by the selected accounts', () => {
    list = [nft({ address: '0x1', name: 'a' }), nft({ address: '0x2', name: 'b' })];
    const { items, modelSelectedAccounts } = useNftGalleryFilters(nfts, []);
    set(modelSelectedAccounts, [account('0x2')]);
    expect(get(items).map(n => n.name)).toEqual(['b']);
  });

  it('should validate the sort key on update', () => {
    const { modelSortBy, updateSortBy } = useNftGalleryFilters(nfts, []);
    updateSortBy('collection');
    expect(get(modelSortBy)).toBe('collection');
    expect(() => updateSortBy('price')).toThrow();
  });
});

describe('compareNames', () => {
  it('should keep a missing name last in both directions', () => {
    expect(compareNames(null, 'a', false)).toBeGreaterThan(0);
    expect(compareNames(null, 'a', true)).toBeGreaterThan(0);
    expect(compareNames(undefined, null, false)).toBe(0);
  });
});
