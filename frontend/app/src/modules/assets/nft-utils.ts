import { getNftAssetIdDetail } from '@rotki/common';
import { truncateAddress } from '@/modules/core/common/display/truncate';
import positionContracts from './liquidity-positions.json';

export function isNft(address?: string): boolean {
  if (!address)
    return false;

  return address.startsWith('_nft_');
}

/** Whether an identifier belongs to an ERC721 or ERC1155 token. */
export function isEvmNft(identifier?: string): boolean {
  if (!identifier)
    return false;

  return identifier.startsWith('eip155:') && (identifier.includes('/erc721:') || identifier.includes('/erc1155:'));
}

const ETHEREUM_NFT = /^eip155:1\/(erc721|erc1155):([^/]+)\/(.+)$/;

/**
 * The identifier that the NFT module gives to an Ethereum NFT token that `owner` holds, as
 * `_nft_<contract>_<id>`, followed by the owner for ERC1155. Undefined for any other asset.
 */
export function toNftModuleId(identifier: string, owner: string): string | undefined {
  const match = ETHEREUM_NFT.exec(identifier);
  if (!match)
    return undefined;

  const [, kind, contract, id] = match;
  return kind === 'erc721' ? `_nft_${contract}_${id}` : `_nft_${contract}_${id}_${owner}`;
}

/** Whether an identifier belongs to an ERC721 or ERC1155 token or a Solana SPL NFT. */
export function isTokenNft(identifier?: string): boolean {
  if (!identifier)
    return false;

  return isEvmNft(identifier) || identifier.startsWith('solana/nft:');
}

/** Whether an identifier represents any non-fungible asset format supported by rotki. */
export function isNonFungible(identifier?: string): boolean {
  return isNft(identifier) || isTokenNft(identifier);
}

const positionManagers = new Set(positionContracts.map(contract => contract.toLowerCase()));

/** Only collectibles follow the NFT inclusion setting. Position tokens represent liquidity. */
export function isCollectible(identifier: string): boolean {
  if (!isNonFungible(identifier))
    return false;

  if (isNft(identifier)) {
    const [, , contract] = identifier.split('_');
    return !positionManagers.has(`eip155:1/erc721:${contract?.toLowerCase()}`);
  }

  return !positionManagers.has(identifier.slice(0, identifier.lastIndexOf('/')).toLowerCase());
}

/**
 * Adds the token ID to the name of an ERC721 or ERC1155 token, as `Invisible Friends #7`.
 *
 * @remarks
 * Every token of a collection carries the name of its contract, so the ID is all that tells two of
 * them apart. Long IDs are shortened in the middle. The result is for display and must not be saved
 * as the name of the asset.
 */
export function withNftId<T extends string | null | undefined>(identifier: string, name: T): T | string {
  if (!name || !isEvmNft(identifier))
    return name;

  const nftId = getNftAssetIdDetail(identifier)?.nftId;
  if (!nftId)
    return name;

  const shortId = truncateAddress(nftId);
  if (name.endsWith(`#${nftId}`) || name.endsWith(`#${shortId}`))
    return name;

  return `${name} #${shortId}`;
}
