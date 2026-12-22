import type { Nft } from '@/modules/assets/nfts';
import type { NftPrice } from '@/modules/assets/prices/price-types';
import { bigNumberify } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useNftGalleryData } from './use-nft-gallery-data';

const { spies, whitelist } = await vi.hoisted(async () => ({
  spies: {
    fetchNfts: vi.fn(),
    fetchNftsPrices: vi.fn(),
  },
  whitelist: (await import('vue')).ref<string[]>([]),
}));

vi.mock('@/modules/settings/use-setting', () => ({
  useSetting: (): object => whitelist,
}));

vi.mock('@/modules/assets/use-asset-nft', () => ({
  useNfts: (): object => ({ fetchNfts: spies.fetchNfts }),
}));
vi.mock('@/modules/assets/api/use-asset-prices-api', () => ({
  useAssetPricesApi: (): object => ({ fetchNftsPrices: spies.fetchNftsPrices }),
}));

/**
 * Builds one fully populated NFT fixture.
 *
 * @remarks
 * A real object rather than a stub: the composable copies each entry with `{ ...nft }`, and a
 * proxy-backed stand-in answers properties without owning any keys, so spreading one yields `{}`.
 */
function nft(tokenIdentifier: string, blockedDomain: string | null = null, amount = 1): Nft {
  return {
    amount: bigNumberify(amount),
    backgroundColor: null,
    blockedDomain,
    collection: { address: '0xc0', name: 'Collection' },
    externalLink: undefined,
    imageUrl: null,
    name: tokenIdentifier,
    permalink: null,
    price: bigNumberify(1),
    priceAsset: 'USD',
    priceInAsset: bigNumberify(1),
    tokenIdentifier,
  };
}

describe('useNftGalleryData', () => {
  afterEach(() => {
    vi.clearAllMocks();
  });

  it('should store the fetched nfts and stop loading', async () => {
    spies.fetchNfts.mockResolvedValue({ result: { addresses: { '0x1': [] }, collections: [], entriesFound: 3, entriesLimit: 10 } });
    const data = useNftGalleryData();
    await data.fetchNfts();
    expect(get(data.total)).toBe(3);
    expect(get(data.limit)).toBe(10);
    expect(get(data.perAccount)).toEqual({ '0x1': [] });
    expect(get(data.loading)).toBe(false);
  });

  it('should record the error message on a failed fetch', async () => {
    spies.fetchNfts.mockResolvedValue({ message: 'entries limit reached' });
    const data = useNftGalleryData();
    await data.fetchNfts();
    expect(get(data.error)).toBe('entries limit reached');

    spies.fetchNfts.mockResolvedValue({ result: { addresses: {}, collections: [], entriesFound: 0, entriesLimit: 10 } });
    await data.fetchNfts();
    expect(get(data.error)).toBe('');
  });

  it('should flatten per-account nfts and attach the address', async () => {
    spies.fetchNfts.mockResolvedValue({
      result: { addresses: { '0xabc': [nft('t1'), nft('t2')] }, collections: [], entriesFound: 2, entriesLimit: 10 },
    });
    const data = useNftGalleryData();
    await data.fetchNfts();
    const nfts = get(data.nfts);
    expect(nfts).toHaveLength(2);
    expect(nfts[0]).toMatchObject({ address: '0xabc', tokenIdentifier: 't1' });
  });

  it('should value an nft at its price times the amount', async () => {
    spies.fetchNfts.mockResolvedValue({
      result: { addresses: { '0xabc': [nft('t1'), nft('t2', null, 12)] }, collections: [], entriesFound: 2, entriesLimit: 10 },
    });
    const data = useNftGalleryData();
    await data.fetchNfts();
    expect(get(data.nfts).map(({ value }) => value.toNumber())).toEqual([1, 12]);
  });

  it('should keep the collection holdings, which count the nfts past the plan limit', async () => {
    const holding = { address: '0xc0', name: 'Collection', nfts: 14, owner: '0xabc', shown: 1, value: bigNumberify(30) };
    spies.fetchNfts.mockResolvedValue({
      result: { addresses: { '0xabc': [nft('t1')] }, collections: [holding], entriesFound: 14, entriesLimit: 10 },
    });
    const data = useNftGalleryData();
    await data.fetchNfts();
    expect(get(data.collections)).toEqual([holding]);
  });

  it('should fetch again once the user allows a domain, but only if an nft is blocked', async () => {
    spies.fetchNfts.mockResolvedValue({
      result: { addresses: { '0xabc': [nft('t1', 'apes.example')] }, collections: [], entriesFound: 1, entriesLimit: 10 },
    });
    const data = useNftGalleryData();
    await data.fetchNfts();

    spies.fetchNfts.mockResolvedValue({
      result: { addresses: { '0xabc': [nft('t1')] }, collections: [], entriesFound: 1, entriesLimit: 10 },
    });
    set(whitelist, ['apes.example']);
    await flushPromises();
    expect(spies.fetchNfts).toHaveBeenCalledTimes(2);
    expect(get(data.nfts)[0].blockedDomain).toBeNull();

    set(whitelist, ['apes.example', 'other.example']);
    await flushPromises();
    expect(spies.fetchNfts).toHaveBeenCalledTimes(2);
  });

  it('should fetch again after a fetch during which the user allowed a domain', async () => {
    let finish: (value: object) => void = () => {};
    spies.fetchNfts.mockReturnValueOnce(new Promise((resolve) => {
      finish = resolve;
    }));
    spies.fetchNfts.mockResolvedValue({
      result: { addresses: { '0xabc': [nft('t1')] }, collections: [], entriesFound: 1, entriesLimit: 10 },
    });
    const data = useNftGalleryData();
    const fetching = data.fetchNfts();
    set(whitelist, ['late.example']);
    await flushPromises();
    expect(spies.fetchNfts).toHaveBeenCalledTimes(1);

    finish({ result: { addresses: { '0xabc': [nft('t1', 'late.example')] }, collections: [], entriesFound: 1, entriesLimit: 10 } });
    await fetching;
    expect(spies.fetchNfts).toHaveBeenCalledTimes(2);
    expect(get(data.nfts)[0].blockedDomain).toBeNull();
    expect(get(data.loading)).toBe(false);
  });

  it('should apply a manually-entered price to the matching nft', async () => {
    spies.fetchNftsPrices.mockResolvedValue([
      createMock<NftPrice>({
        asset: 't1',
        manuallyInput: true,
        price: bigNumberify(5),
        priceAsset: 'ETH',
        priceInAsset: bigNumberify(2),
      }),
    ]);
    spies.fetchNfts.mockResolvedValue({
      result: { addresses: { '0xabc': [nft('t1', null, 3)] }, collections: [], entriesFound: 1, entriesLimit: 10 },
    });
    const data = useNftGalleryData();
    await data.fetchNfts();
    await data.fetchPrices();
    const nfts = get(data.nfts);
    expect(nfts[0]).toMatchObject({ price: bigNumberify(5), priceAsset: 'ETH' });
    expect(nfts[0].value.toNumber()).toBe(15);
  });

  it('should key fetched prices by asset', async () => {
    spies.fetchNftsPrices.mockResolvedValue([createMock<NftPrice>({ asset: 't1' })]);
    const data = useNftGalleryData();
    await data.fetchPrices();
    expect(get(data.prices)).toHaveProperty('t1');
  });

  it('should capture a price fetch error', async () => {
    spies.fetchNftsPrices.mockRejectedValue(new Error('price boom'));
    const data = useNftGalleryData();
    await data.fetchPrices();
    expect(get(data.priceError)).toBe('price boom');
  });
});
