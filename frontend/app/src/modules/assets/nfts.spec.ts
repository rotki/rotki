import { describe, expect, it } from 'vitest';
import { NftResponse } from '@/modules/assets/nfts';

function response(collection: unknown, collections: unknown[] = []): unknown {
  return {
    addresses: {
      '0xabc': [{
        amount: '3',
        backgroundColor: null,
        blockedDomain: null,
        collection,
        externalLink: null,
        imageUrl: null,
        isFloorPrice: false,
        name: 'An NFT',
        permalink: null,
        price: '1.5',
        priceAsset: 'ETH',
        priceInAsset: '1.5',
        tokenIdentifier: '_nft_0xabc_1',
      }],
    },
    collections,
    entriesFound: 1,
    entriesLimit: 100,
  };
}

describe('nftResponse', () => {
  it('should parse an nft whose collection has no name', () => {
    const result = NftResponse.safeParse(response({ address: '0xc0', name: null }));

    expect(result.success).toBe(true);
    expect(result.data?.addresses['0xabc'][0].collection).toEqual({ address: '0xc0', name: null });
  });

  it('should parse the amount and the collection holdings', () => {
    const result = NftResponse.safeParse(response(
      { address: '0xc0', name: 'Punks' },
      [{ address: '0xc0', name: 'Punks', nfts: 14, owner: '0xabc', shown: 1, value: '30.5' }],
    ));

    expect(result.success).toBe(true);
    expect(result.data?.addresses['0xabc'][0].amount.toNumber()).toBe(3);
    expect(result.data?.collections[0].value.toNumber()).toBe(30.5);
  });

  it('should still reject a malformed collection', () => {
    expect(NftResponse.safeParse(response({ name: 42 })).success).toBe(false);
    expect(NftResponse.safeParse(response(null)).success).toBe(false);
  });
});
