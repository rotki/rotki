import { server } from '@test/setup-files/server';
import { type DefaultBodyType, http, HttpResponse } from 'msw';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const backendUrl = process.env.VITE_BACKEND_URL;
const colibriUrl = `${backendUrl}/colibri`;

vi.unmock('@/modules/assets/api/use-asset-info-api');

describe('composables/api/assets/info', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  async function getApi(): Promise<ReturnType<typeof import('./use-asset-info-api').useAssetInfoApi>> {
    const { useAssetInfoApi } = await import('./use-asset-info-api');
    return useAssetInfoApi();
  }

  describe('assetMapping', () => {
    it('should fetch asset mapping for identifiers', async () => {
      const debtToken = 'eip155:1/erc20:0x72E95b8931767C79bA4EeE721354d6E99a61D004';
      let capturedBody: DefaultBodyType = null;

      server.use(
        http.post(`${colibriUrl}/assets/mappings`, async ({ request }) => {
          capturedBody = await request.json();
          return HttpResponse.json({
            result: {
              assets: {
                ETH: {
                  name: 'Ethereum',
                  symbol: 'ETH',
                  asset_type: 'own chain',
                  is_custom_asset: false,
                  collection_id: null,
                },
                BTC: {
                  name: 'Bitcoin',
                  symbol: 'BTC',
                  asset_type: 'own chain',
                  is_custom_asset: false,
                  collection_id: null,
                },
                [debtToken]: {
                  name: 'Aave Ethereum Variable Debt USDC',
                  symbol: 'variableDebtEthUSDC',
                  asset_type: 'evm token',
                  protocol: 'aave-v3',
                  is_liability: true,
                },
              },
              asset_collections: {},
            },
            message: '',
          });
        }),
      );

      const { assetMapping } = await getApi();
      const result = await assetMapping(['ETH', 'BTC', debtToken]);

      expect(capturedBody).toEqual({ identifiers: ['ETH', 'BTC', debtToken] });
      expect(result.assets.ETH).toBeDefined();
      expect(result.assets.ETH.name).toBe('Ethereum');
      expect(result.assets.ETH.isLiability).toBeUndefined();
      expect(result.assets.BTC.symbol).toBe('BTC');
      expect(result.assets[debtToken].isLiability).toBe(true);
    });

    it('should tell two tokens of one collection apart by their ID', async () => {
      const collection = 'eip155:1/erc1155:0x0905b2277Df5c7dD6C5e3399Ece8a36621aebE85';
      const token = { asset_type: 'evm token', evm_chain: 'ethereum', name: 'Friends', symbol: 'IFE' };

      server.use(
        http.post(`${colibriUrl}/assets/mappings`, () =>
          HttpResponse.json({
            result: { asset_collections: {}, assets: { [`${collection}/1`]: token, [`${collection}/7`]: token } },
            message: '',
          })),
      );

      const { assetMapping } = await getApi();
      const { assets } = await assetMapping([`${collection}/1`, `${collection}/7`]);

      expect(assets[`${collection}/1`]).toMatchObject({ name: 'Friends #1', symbol: 'IFE' });
      expect(assets[`${collection}/7`]).toMatchObject({ name: 'Friends #7', symbol: 'IFE' });
    });

    it('should handle empty identifiers', async () => {
      server.use(
        http.post(`${colibriUrl}/assets/mappings`, () =>
          HttpResponse.json({
            result: {
              assets: {},
              asset_collections: {},
            },
            message: '',
          })),
      );

      const { assetMapping } = await getApi();
      const result = await assetMapping([]);

      expect(result.assets).toEqual({});
    });

    it('should throw error on failure', async () => {
      server.use(
        http.post(`${colibriUrl}/assets/mappings`, () =>
          HttpResponse.json({
            result: null,
            message: 'Failed to fetch mappings',
          })),
      );

      const { assetMapping } = await getApi();

      await expect(assetMapping(['ETH']))
        .rejects
        .toThrow('Failed to fetch mappings');
    });
  });

  describe('assetSearch', () => {
    it('should search assets with basic query', async () => {
      let capturedBody: DefaultBodyType = null;

      server.use(
        http.post(`${colibriUrl}/assets/search/levenshtein`, async ({ request }) => {
          capturedBody = await request.json();
          return HttpResponse.json({
            result: [
              {
                identifier: 'ETH',
                name: 'Ethereum',
                symbol: 'ETH',
                asset_type: 'own chain',
              },
              {
                identifier: 'eip155:1/erc20:0x1234',
                name: 'Ethereum Token',
                symbol: 'ETHTK',
                asset_type: 'evm token',
              },
            ],
            message: '',
          });
        }),
      );

      const { assetSearch } = await getApi();
      const result = await assetSearch({ value: 'eth' });

      expect(capturedBody).toEqual({
        value: 'eth',
        limit: 25,
      });
      expect(result).toHaveLength(2);
      expect(result[0].identifier).toBe('ETH');
    });

    it('should add the token ID to the name of a collectible', async () => {
      const identifier = 'eip155:1/erc721:0x0905b2277Df5c7dD6C5e3399Ece8a36621aebE85/7';

      server.use(
        http.post(`${colibriUrl}/assets/search/levenshtein`, () =>
          HttpResponse.json({
            result: [{ asset_type: 'evm token', identifier, name: 'Friends', symbol: 'IFE' }],
            message: '',
          })),
      );

      const { assetSearch } = await getApi();
      const [asset] = await assetSearch({ value: 'friends' });

      expect(asset).toMatchObject({ identifier, name: 'Friends #7' });
    });

    it('should search with all parameters', async () => {
      let capturedBody: DefaultBodyType = null;

      server.use(
        http.post(`${colibriUrl}/assets/search/levenshtein`, async ({ request }) => {
          capturedBody = await request.json();
          return HttpResponse.json({
            result: [
              {
                identifier: 'eip155:1/erc20:0x1234',
                name: 'Test Token',
                symbol: 'TEST',
                asset_type: 'evm token',
              },
            ],
            message: '',
          });
        }),
      );

      const { assetSearch } = await getApi();
      await assetSearch({
        value: 'test',
        evmChain: 'ethereum',
        assetType: 'evm token',
        address: '0x1234',
        limit: 10,
        nftHandling: 'include',
      });

      expect(capturedBody).toEqual({
        value: 'test',
        evm_chain: 'ethereum',
        asset_type: 'evm token',
        address: '0x1234',
        limit: 10,
        nft_handling: 'include',
      });
    });

    it('should send the nft handling verbatim when asking for nfts alone', async () => {
      let capturedBody: any;
      server.use(
        http.post(`${colibriUrl}/assets/search/levenshtein`, async ({ request }) => {
          capturedBody = await request.json();
          return HttpResponse.json({ message: '', result: [] });
        }),
      );

      const { assetSearch } = await getApi();
      await assetSearch({ limit: 10, nftHandling: 'show_only', value: 'test' });

      expect(capturedBody).toMatchObject({ nft_handling: 'show_only' });
    });

    it('should handle empty search results', async () => {
      server.use(
        http.post(`${colibriUrl}/assets/search/levenshtein`, () =>
          HttpResponse.json({
            result: [],
            message: '',
          })),
      );

      const { assetSearch } = await getApi();
      const result = await assetSearch({ value: 'nonexistent' });

      expect(result).toEqual([]);
    });

    it('should throw error on failure', async () => {
      server.use(
        http.post(`${colibriUrl}/assets/search/levenshtein`, () =>
          HttpResponse.json({
            result: null,
            message: 'Search failed',
          })),
      );

      const { assetSearch } = await getApi();

      await expect(assetSearch({ value: 'eth' }))
        .rejects
        .toThrow('Search failed');
    });
  });

  describe('erc20details', () => {
    it('should fetch ERC20 details as async task', async () => {
      let capturedParams: URLSearchParams | null = null;

      server.use(
        http.get(`${backendUrl}/api/1/blockchains/evm/erc20details`, ({ request }) => {
          const url = new URL(request.url);
          capturedParams = url.searchParams;
          return HttpResponse.json({
            result: { task_id: 123 },
            message: '',
          });
        }),
      );

      const { erc20details } = await getApi();
      const result = await erc20details({
        address: '0x1234567890abcdef1234567890abcdef12345678',
        evmChain: 'ethereum',
      });

      expect(capturedParams!.get('async_query')).toBe('true');
      expect(capturedParams!.get('address')).toBe('0x1234567890abcdef1234567890abcdef12345678');
      expect(capturedParams!.get('evm_chain')).toBe('ethereum');
      expect(result.taskId).toBe(123);
    });

    it('should throw error on failure', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/blockchains/evm/erc20details`, () =>
          HttpResponse.json({
            result: null,
            message: 'Failed to fetch ERC20 details',
          })),
      );

      const { erc20details } = await getApi();

      await expect(erc20details({
        address: '0x1234',
        evmChain: 'ethereum',
      }))
        .rejects
        .toThrow('Failed to fetch ERC20 details');
    });
  });
});
