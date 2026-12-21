import { describe, expect, it } from 'vitest';
import { getNftMediaSources, type NftMediaSettings } from '@/modules/balances/nft/nft-media';
import { api } from '@/modules/core/api/rotki-api';
import { NftMediaPolicy } from '@/modules/settings/types/nft-media';

const CID = 'QmPbxeGcXhYQQNgsC6a36dDyYUcHgMLnGKnF8pVFmGsvqi';

function sources(url: string, settings: Partial<NftMediaSettings> = {}): string[] {
  return getNftMediaSources(url, {
    ipfsGateway: '',
    policy: NftMediaPolicy.WHITELISTED,
    whitelist: [],
    ...settings,
  });
}

describe('nft-media', () => {
  it.each([
    `ipfs://${CID}/1.png`,
    `ipfs://ipfs/${CID}/1.png`,
    `https://somebody.example/ipfs/${CID}/1.png`,
  ])('should read %s only through the gateways of rotki', (url) => {
    expect(sources(url)).toEqual([
      `https://ipfs.filebase.io/ipfs/${CID}/1.png`,
      `https://gateway.pinata.cloud/ipfs/${CID}/1.png`,
      `https://ipfs.4everland.io/ipfs/${CID}/1.png`,
    ]);
  });

  it.each([
    ['https://my.node', `https://my.node/ipfs/${CID}`],
    ['http://localhost:8080/ipfs/', `http://localhost:8080/ipfs/${CID}`],
    ['https://my.node/ipfs?token=secret', `https://my.node/ipfs/${CID}?token=secret`],
  ])('should try the gateway %s of the user first', (ipfsGateway, expected) => {
    expect(sources(`ipfs://${CID}`, { ipfsGateway })[0]).toBe(expected);
  });

  it('should read an image that is stored on chain from the backend, and no other file', () => {
    const file = `${'ab'.repeat(32)}.svg`;
    expect(sources(`stored:${file}`)).toEqual([api.buildUrl(`nfts/images/${file}`)]);
    expect(sources('stored:../../global.db')).toEqual([]);
  });

  it.each([
    ['ar://abc/1.png', 'https://arweave.net/abc/1.png'],
    ['https://arweave.net/abc', 'https://arweave.net/abc'],
    ['https://xyz.arweave.net/abc', 'https://xyz.arweave.net/abc'],
    ['data:image/svg+xml;base64,AAAA', 'data:image/svg+xml;base64,AAAA'],
  ])('should always load %s', (url, expected) => {
    expect(sources(url)).toEqual([expected]);
  });

  it('should load other servers only when their domain is allowed', () => {
    const url = 'https://cdn.example.com/1.png';
    expect(sources(url)).toEqual([]);
    expect(sources(url, { whitelist: ['example.com'] })).toEqual([url]);
    expect(sources(url, { policy: NftMediaPolicy.ALL })).toEqual([url]);
  });

  it.each([
    'https://evil.example/x@opensea.io',
    'https://evil.example/a.png?u=@opensea.io',
    'https://opensea.io@evil.example/a.png',
    'https://notopensea.io/a.png',
    'https://opensea.io.evil.example/a.png',
    'https://evil.example\\@opensea.io/a.png',
    'https://evil.example/ipfs/not-a-cid',
  ])('should not take %s for an allowed domain', (url) => {
    expect(sources(url, { whitelist: ['opensea.io'] })).toEqual([]);
  });

  it.each(['javascript:alert(1)', 'data:text/html,hi', 'file:///etc/passwd', '/relative.png', 'http://opensea.io/1.png', 'http://arweave.net/1'])('should never load %s', (url) => {
    expect(sources(url, { policy: NftMediaPolicy.ALL })).toEqual([]);
    expect(sources(url, { whitelist: ['opensea.io'] })).toEqual([]);
  });

  it('should read a file of an http gateway through the gateways of rotki', () => {
    expect(sources(`http://somebody.example/ipfs/${CID}`)[0]).toBe(`https://ipfs.filebase.io/ipfs/${CID}`);
  });
});
