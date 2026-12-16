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
