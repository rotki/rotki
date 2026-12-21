import type { Balances } from '@/modules/accounts/blockchain-accounts';
import type { BlockchainAssetBalances } from '@/modules/balances/types/blockchain-balances';
import { Blockchain } from '@rotki/common';
import { toNftModuleId } from '@/modules/assets/nft-utils';

/**
 * The blockchain balances without the tokens of the hidden NFTs.
 *
 * @remarks
 * An NFT is ignored or excluded from valuation by the identifier of the NFT module, while the
 * balances hold its token. The identifier of an ERC1155 NFT names its owner, so this is decided
 * for each account and the units that another account holds stay.
 *
 * @param balances - the balances of every chain
 * @param hiddenNfts - the NFT module's identifiers of the NFTs to leave out
 */
export function withoutHiddenNfts(balances: Balances, hiddenNfts: ReadonlySet<string>): Balances {
  const accounts = balances[Blockchain.ETH];
  if (hiddenNfts.size === 0 || !accounts)
    return balances;

  const kept: BlockchainAssetBalances = {};
  for (const [address, account] of Object.entries(accounts)) {
    const assets = Object.fromEntries(Object.entries(account.assets).filter(([asset]) => {
      const nftId = toNftModuleId(asset, address);
      return !nftId || !hiddenNfts.has(nftId);
    }));
    kept[address] = { ...account, assets };
  }
  return { ...balances, [Blockchain.ETH]: kept };
}
