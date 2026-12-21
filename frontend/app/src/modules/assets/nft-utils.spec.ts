import { describe, expect, it } from 'vitest';
import { isEvmNft, isNft, isNonFungible, isTokenNft, toNftModuleId, withNftId } from '@/modules/assets/nft-utils';

describe('nFT identifier utilities', () => {
  it.each([
    '_nft_0x123_1',
    'eip155:1/erc721:0x123/1',
    'eip155:137/erc721:0x456/2',
    'eip155:1/erc1155:0x123/7',
    'solana/nft:Mint111',
  ])('should classify %s as non-fungible', (identifier) => {
    expect(isNonFungible(identifier)).toBe(true);
  });

  it.each([
    'eip155:1/erc20:0x123',
    'other_chain/erc721:not_an_evm_nft',
    'other_chain/erc1155:not_an_evm_nft',
    'solana/token:Mint111',
  ])('should not classify %s as non-fungible', (identifier) => {
    expect(isNonFungible(identifier)).toBe(false);
  });

  it('should preserve the legacy NFT-module distinction', () => {
    expect(isNft('_nft_0x123_1')).toBe(true);
    expect(isNft('eip155:1/erc721:0x123/1')).toBe(false);
    expect(isTokenNft('_nft_0x123_1')).toBe(false);
  });

  it('should tell EVM NFTs from Solana ones', () => {
    expect(isEvmNft('eip155:1/erc721:0x123/1')).toBe(true);
    expect(isEvmNft('eip155:1/erc1155:0x123/1')).toBe(true);
    expect(isEvmNft('solana/nft:Mint111')).toBe(false);
  });
});

describe('toNftModuleId', () => {
  it.each([
    ['eip155:1/erc721:0x123/7', '_nft_0x123_7'],
    ['eip155:1/erc1155:0x123/7', '_nft_0x123_7_0xA'],
    ['eip155:10/erc721:0x123/7', undefined],
    ['eip155:1/erc721:0x123', undefined],
    ['eip155:1/erc20:0x123', undefined],
    ['ETH', undefined],
  ])('should map %s to %s', (identifier, expected) => {
    expect(toNftModuleId(identifier, '0xA')).toBe(expected);
  });
});

describe('withNftId', () => {
  const CONTRACT = '0x0905b2277Df5c7dD6C5e3399Ece8a36621aebE85';

  it.each(['erc721', 'erc1155'])('should add the token ID to the name of an %s token', (kind) => {
    expect(withNftId(`eip155:1/${kind}:${CONTRACT}/0`, 'Friends')).toBe('Friends #0');
  });

  it('should shorten a long ID', () => {
    const id = '63696860322879532950422636248045700974445885945239296243379094347434336190964';
    expect(withNftId(`eip155:1/erc1155:${CONTRACT}/${id}`, 'Friends')).toBe('Friends #6369...0964');
    expect(withNftId(`eip155:1/erc1155:${CONTRACT}/${id}`, 'Friends #6369...0964')).toBe('Friends #6369...0964');
    expect(withNftId(`eip155:1/erc1155:${CONTRACT}/${id}`, `Friends #${id}`)).toBe(`Friends #${id}`);
  });

  it('should not repeat an ID the name already ends with', () => {
    const identifier = `eip155:1/erc721:${CONTRACT}/7`;
    expect(withNftId(identifier, 'Friends #7')).toBe('Friends #7');
    expect(withNftId(identifier, 'Friends #17')).toBe('Friends #17 #7');
  });

  it('should leave other assets and missing names alone', () => {
    expect(withNftId(`eip155:1/erc20:${CONTRACT}`, 'Dai')).toBe('Dai');
    expect(withNftId(`eip155:1/erc721:${CONTRACT}`, 'Friends')).toBe('Friends');
    expect(withNftId(`_nft_${CONTRACT}_7`, 'Friends')).toBe('Friends');
    expect(withNftId(`eip155:1/erc721:${CONTRACT}/7`, undefined)).toBeUndefined();
    expect(withNftId(`eip155:1/erc721:${CONTRACT}/7`, null)).toBeNull();
  });
});
