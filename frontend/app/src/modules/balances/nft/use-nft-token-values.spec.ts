import { createTestBalance } from '@test/utils/create-data';
import { get } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useNftTokenValues } from '@/modules/balances/nft/use-nft-token-values';
import { useBalancesStore } from '@/modules/balances/use-balances-store';

const { hydrate, refreshPrices } = vi.hoisted(() => ({
  hydrate: vi.fn<() => Promise<void>>(),
  refreshPrices: vi.fn<() => Promise<void>>(),
}));

vi.mock('@/modules/assets/prices/use-price-refresh', () => ({
  usePriceRefresh: (): object => ({ refreshPrices }),
}));

vi.mock('@/modules/balances/use-balance-hydration', () => ({
  useBalanceHydration: (): object => ({ hydrate }),
}));

const ERC721 = 'eip155:1/erc721:0x524cAB2ec69124574082676e6F654a18df49A048/1';
const ERC1155 = 'eip155:1/erc1155:0x495f947276749Ce646f68AC8c248420045cb7b5e/1';

function holdOnEthereum(assets: string[], amount = 1, value = 10): void {
  useBalancesStore().updateBalances('eth', {
    perAccount: {
      eth: {
        '0xA': {
          assets: Object.fromEntries(assets.map(asset => [asset, { address: createTestBalance(amount, value) }])),
          liabilities: {},
        },
      },
    },
    totals: { assets: {}, liabilities: {} },
  });
}

describe('useNftTokenValues', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    hydrate.mockResolvedValue(undefined);
    refreshPrices.mockResolvedValue(undefined);
  });

  it('should price the held NFTs before reading the balances that a removed price is taken out of', async () => {
    holdOnEthereum(['ETH', ERC721, ERC1155]);

    await useNftTokenValues().refreshNftTokenValues();

    expect(refreshPrices).toHaveBeenCalledExactlyOnceWith(false, [ERC721, ERC1155]);
    expect(hydrate).toHaveBeenCalledExactlyOnceWith({ blockchain: 'eth' });
    expect(refreshPrices).toHaveBeenCalledBefore(hydrate);
  });

  it('should only read the balances without a held NFT, since a refresh can find the first one', async () => {
    holdOnEthereum(['ETH']);

    await useNftTokenValues().refreshNftTokenValues();

    expect(refreshPrices).not.toHaveBeenCalled();
    expect(hydrate).toHaveBeenCalledExactlyOnceWith({ blockchain: 'eth' });
  });

  it('should change the key with the held NFTs and their amounts, and not with their value', () => {
    const { heldNftsKey } = useNftTokenValues();
    holdOnEthereum(['ETH']);
    expect(get(heldNftsKey)).toBe('');

    holdOnEthereum(['ETH', ERC1155]);
    const one = get(heldNftsKey);
    expect(one).toContain(ERC1155);

    holdOnEthereum([ERC1155, 'ETH'], 1, 20);
    expect(get(heldNftsKey)).toBe(one);

    holdOnEthereum(['ETH', ERC1155], 3);
    const three = get(heldNftsKey);
    expect(three).not.toBe(one);

    holdOnEthereum(['ETH', ERC721, ERC1155], 3);
    const both = get(heldNftsKey);
    expect(both).not.toBe(three);

    holdOnEthereum([ERC1155, ERC721, 'ETH'], 3);
    expect(get(heldNftsKey)).toBe(both);
  });
});
