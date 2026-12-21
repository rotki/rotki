import type { Balances } from '@/modules/accounts/blockchain-accounts';
import { createTestBalance } from '@test/utils/create-data';
import { describe, expect, it } from 'vitest';
import { withoutHiddenNfts } from '@/modules/balances/aggregation/core/hidden-nfts';

const ERC721 = 'eip155:1/erc721:0xC/1';
const ERC1155 = 'eip155:1/erc1155:0xD/2';

function balancesOf(...assets: string[]): Balances[string][string] {
  return {
    assets: Object.fromEntries(assets.map(asset => [asset, { address: createTestBalance(1, 1) }])),
    liabilities: {},
  };
}

function heldAssets(balances: Balances): Record<string, string[]> {
  return Object.fromEntries(Object.entries(balances.eth).map(([address, { assets }]) => [address, Object.keys(assets)]));
}

describe('withoutHiddenNfts', () => {
  const balances: Balances = {
    eth: {
      '0xA': balancesOf('ETH', ERC721, ERC1155),
      '0xB': balancesOf(ERC1155),
    },
    optimism: { '0xA': balancesOf('ETH') },
  };

  it('should leave out the token of a hidden NFT, for its owner only when it is an ERC1155 one', () => {
    const shown = withoutHiddenNfts(balances, new Set(['_nft_0xC_1', '_nft_0xD_2_0xA']));

    expect(heldAssets(shown)).toEqual({ '0xA': ['ETH'], '0xB': [ERC1155] });
    expect(shown.optimism).toBe(balances.optimism);
  });

  it('should keep the same balances when there is nothing to hide', () => {
    expect(withoutHiddenNfts(balances, new Set())).toBe(balances);
    expect(withoutHiddenNfts({ optimism: balances.optimism }, new Set(['_nft_0xC_1']))).toEqual({ optimism: balances.optimism });
  });
});
