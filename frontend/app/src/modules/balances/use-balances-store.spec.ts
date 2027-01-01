import { bigNumberify, Blockchain } from '@rotki/common';
import { createTestBalance } from '@test/utils/create-data';
import { get, set } from '@vueuse/shared';
import { cloneDeep } from 'es-toolkit';
import { createPinia, setActivePinia, storeToRefs } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import { AssetPriceResponse, type AssetPrices } from '@/modules/assets/prices/price-types';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import { useBlockchainTotalSummary } from '@/modules/balances/blockchain/use-blockchain-total-summary';
import { useBalancePricesStore } from '@/modules/balances/use-balance-prices-store';
import { useBalancesStore } from '@/modules/balances/use-balances-store';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { BalanceSource } from '@/modules/settings/types/frontend-settings';

describe('useBalancesStore', () => {
  let store: ReturnType<typeof useBalancesStore>;

  beforeEach(() => {
    const pinia = createPinia();
    setActivePinia(pinia);
    store = useBalancesStore();
  });

  it('should not show the token of an NFT that is ignored or excluded from valuation', () => {
    const { balances, visibleBalances } = storeToRefs(store);
    const { ignoredAssets, valuationExcludedAssets } = storeToRefs(useAssetsStore());
    const ids = ['1', '2', '3'];
    store.updateBalances(Blockchain.ETH, {
      perAccount: {
        [Blockchain.ETH]: {
          '0xacc': {
            assets: Object.fromEntries(ids.map(id => [`eip155:1/erc721:0xC/${id}`, { address: { amount: bigNumberify(1), value: bigNumberify(1) } }])),
            liabilities: {},
          },
        },
      },
      totals: { assets: {}, liabilities: {} },
    });

    set(ignoredAssets, ['_nft_0xC_1']);
    set(valuationExcludedAssets, ['_nft_0xC_2']);

    expect(Object.keys(get(visibleBalances).eth['0xacc'].assets)).toEqual(['eip155:1/erc721:0xC/3']);
    expect(Object.keys(get(balances).eth['0xacc'].assets)).toHaveLength(3);
  });

  it('should settle the Gnosis total at the remaining holdings after removing a manual POAP price', () => {
    const poap = 'eip155:100/erc721:0x22C1f6050E56d2876009903609a2cC3fEf83B415/7';
    const { prices } = storeToRefs(useBalancePricesStore());
    const { blockchainTotals } = useBlockchainTotalSummary();
    store.updateBalances(Blockchain.GNOSIS, {
      perAccount: {
        gnosis: {
          '0xacc': {
            assets: {
              [poap]: { address: createTestBalance(1, 0) },
              XDAI: { address: createTestBalance(10, 10) },
            },
            liabilities: {},
          },
        },
      },
      totals: { assets: {}, liabilities: {} },
    });

    function applyPrice(price: string, oracle: number): void {
      set(prices, AssetPriceResponse.parse({
        assets: { [poap]: [price, oracle], XDAI: ['1', 1] },
        oracles: { coingecko: 1, default: 12, manualcurrent: 4 },
        targetAsset: 'USD',
      }));
      store.updatePrices(prices);
    }

    applyPrice('42', 4);
    expect(get(blockchainTotals)).toEqual([{ chain: 'gnosis', loading: false, value: bigNumberify(52) }]);
    applyPrice('0', 12);
    expect(get(blockchainTotals)).toEqual([{ chain: 'gnosis', loading: false, value: bigNumberify(10) }]);
  });

  it('should update the balance prices and value', () => {
    const { balances } = storeToRefs(store);
    const { updateBalances, updatePrices } = store;
    const assetPrices: AssetPrices = {
      ETH: {
        isManualPrice: false,
        oracle: 'coingecko',
        usdPrice: null,
        value: bigNumberify(2500),
      },
    };

    const { prices } = storeToRefs(useBalancePricesStore());
    set(prices, assetPrices);

    updateBalances(Blockchain.ETH, {
      perAccount: {
        [Blockchain.ETH]: {
          '0xacc': {
            assets: {
              ETH: {
                address: {
                  amount: bigNumberify(10),
                  value: bigNumberify(20000),
                },
              },
            },
            liabilities: {},
          },
        },
      },
      totals: {
        assets: {
          ETH: {
            address: {
              amount: bigNumberify(10),
              value: bigNumberify(20000),
            },
          },
        },
        liabilities: {},
      },
    });

    updatePrices(assetPrices);

    expect(get(balances).eth['0xacc'].assets.ETH.address).toMatchObject({
      amount: bigNumberify(10),
      value: bigNumberify(25000),
    });
  });

  describe('visibleBalances', () => {
    const ETH_BALANCES = (value: number): Parameters<typeof store.updateBalances>[1] => ({
      perAccount: {
        [Blockchain.ETH]: {
          '0xa': {
            assets: { ETH: { address: { amount: bigNumberify(2), value: bigNumberify(value) } } },
            liabilities: {},
          },
        },
      },
      totals: { assets: {}, liabilities: {} },
    });

    function setThreshold(threshold: string | undefined): void {
      useSettingsRepo().updateFrontend({
        balanceValueThreshold: threshold === undefined ? {} : { [BalanceSource.BLOCKCHAIN]: threshold },
      });
    }

    function price(value: number): AssetPrices {
      return { ETH: { isManualPrice: false, oracle: 'coingecko', usdPrice: null, value: bigNumberify(value) } };
    }

    it('should show everything without a threshold', () => {
      store.updateBalances(Blockchain.ETH, ETH_BALANCES(1));
      expect(Object.keys(store.visibleBalances[Blockchain.ETH])).toStrictEqual(['0xa']);
    });

    it('should hide a small balance from the view but keep it in the state', () => {
      setThreshold('100');
      store.updateBalances(Blockchain.ETH, ETH_BALANCES(1));

      expect(store.visibleBalances[Blockchain.ETH]).toStrictEqual({});
      expect(Object.keys(store.balances[Blockchain.ETH])).toStrictEqual(['0xa']);
    });

    it('should show an unpriced balance once its price makes it worth more than the threshold', () => {
      setThreshold('100');
      store.updateBalances(Blockchain.ETH, ETH_BALANCES(0));
      expect(store.visibleBalances[Blockchain.ETH]).toStrictEqual({});

      store.updatePrices(price(2500));

      expect(Object.keys(store.visibleBalances[Blockchain.ETH])).toStrictEqual(['0xa']);
    });

    it('should hide a balance again when a price drop takes it under the threshold', () => {
      setThreshold('100');
      store.updateBalances(Blockchain.ETH, ETH_BALANCES(5000));

      store.updatePrices(price(10));

      expect(store.visibleBalances[Blockchain.ETH]).toStrictEqual({});
    });

    it('should apply a threshold change to what it already holds', () => {
      store.updateBalances(Blockchain.ETH, ETH_BALANCES(50));
      setThreshold('100');
      expect(store.visibleBalances[Blockchain.ETH]).toStrictEqual({});

      setThreshold('10');
      expect(Object.keys(store.visibleBalances[Blockchain.ETH])).toStrictEqual(['0xa']);
    });

    it('should ignore another source\'s threshold', () => {
      useSettingsRepo().updateFrontend({ balanceValueThreshold: { [BalanceSource.EXCHANGES]: '100' } });
      store.updateBalances(Blockchain.ETH, ETH_BALANCES(1));

      expect(Object.keys(store.visibleBalances[Blockchain.ETH])).toStrictEqual(['0xa']);
    });
  });

  it('should revalue each exchange connection without changing its holdings', () => {
    store.exchangeAccountBalances = {
      kraken: {
        main: { ETH: { amount: bigNumberify(2), value: bigNumberify(4000) } },
        trading: { ETH: { amount: bigNumberify(3), value: bigNumberify(6000) } },
      },
    };

    store.updatePrices({
      ETH: { isManualPrice: false, oracle: 'coingecko', usdPrice: null, value: bigNumberify(2500) },
    });

    expect(store.exchangeAccountBalances.kraken).toEqual({
      main: { ETH: { amount: bigNumberify(2), value: bigNumberify(5000) } },
      trading: { ETH: { amount: bigNumberify(3), value: bigNumberify(7500) } },
    });
  });

  describe('removeIgnoredAssets', () => {
    beforeEach(() => {
      store.balances = {
        btc: {
          bc1q: {
            assets: {
              BTC: {
                address: {
                  amount: bigNumberify(1),
                  value: bigNumberify(50000),
                },
              },
            },
            liabilities: {},
          },
        },
        eth: {
          '0xacc1': {
            assets: {
              DAI: {
                address: {
                  amount: bigNumberify(100),
                  value: bigNumberify(100),
                },
              },
              ETH: {
                address: {
                  amount: bigNumberify(10),
                  value: bigNumberify(25000),
                },
              },
              USDC: {
                address: {
                  amount: bigNumberify(200),
                  value: bigNumberify(200),
                },
              },
            },
            liabilities: {
              DAI: {
                address: {
                  amount: bigNumberify(50),
                  value: bigNumberify(50),
                },
              },
            },
          },
          '0xacc2': {
            assets: {
              ETH: {
                address: {
                  amount: bigNumberify(5),
                  value: bigNumberify(12500),
                },
              },
              USDT: {
                address: {
                  amount: bigNumberify(300),
                  value: bigNumberify(300),
                },
              },
            },
            liabilities: {},
          },
        },
      };
    });

    it('should remove specified assets from all accounts', () => {
      expect(store.balances.eth['0xacc1'].assets).toHaveProperty('ETH');
      store.removeIgnoredAssets(['ETH']);

      expect(store.balances.eth['0xacc1'].assets).not.toHaveProperty('ETH');
      expect(store.balances.eth['0xacc1'].assets).toHaveProperty('USDC');
      expect(store.balances.eth['0xacc1'].assets).toHaveProperty('DAI');
      expect(store.balances.eth['0xacc2'].assets).not.toHaveProperty('ETH');
      expect(store.balances.eth['0xacc2'].assets).toHaveProperty('USDT');
      expect(store.balances.btc.bc1q.assets).toHaveProperty('BTC');
    });

    it('should remove assets from both assets and liabilities', () => {
      store.removeIgnoredAssets(['DAI']);

      expect(store.balances.eth['0xacc1'].assets).not.toHaveProperty('DAI');
      expect(store.balances.eth['0xacc1'].liabilities).not.toHaveProperty('DAI');
      expect(Object.keys(store.balances.eth['0xacc1'].liabilities)).toHaveLength(0);
    });

    it('should remove accounts that become empty after filtering', () => {
      store.removeIgnoredAssets(['ETH', 'USDT']);

      expect(store.balances.eth).not.toHaveProperty('0xacc2');
      expect(store.balances.eth).toHaveProperty('0xacc1');
    });

    it('should remove blockchains that become empty after filtering', () => {
      store.removeIgnoredAssets(['BTC']);

      expect(store.balances).not.toHaveProperty('btc');
    });

    it('should handle multiple assets to filter at once', () => {
      store.removeIgnoredAssets(['ETH', 'BTC']);

      expect(store.balances.eth['0xacc1'].assets).not.toHaveProperty('ETH');
      expect(store.balances).not.toHaveProperty('btc');

      expect(store.balances.eth['0xacc1'].assets).toHaveProperty('DAI');
      expect(store.balances.eth['0xacc1'].assets).toHaveProperty('USDC');
    });

    it('should keep blockchain structure intact for non-filtered assets', () => {
      store.removeIgnoredAssets(['NON_EXISTENT_ASSET']);

      expect(Object.keys(store.balances)).toHaveLength(2);
      expect(Object.keys(store.balances.eth)).toHaveLength(2);
    });

    it('should handle case where all assets are filtered out', () => {
      store.removeIgnoredAssets(['ETH', 'BTC', 'DAI', 'USDC', 'USDT']);

      expect(Object.keys(store.balances)).toHaveLength(0);
    });

    it('should handle empty array of assets to filter', () => {
      const balancesBefore = cloneDeep(store.balances);
      store.removeIgnoredAssets([]);
      expect(store.balances).toEqual(balancesBefore);
    });

    it('should preserve value of non-filtered assets', () => {
      store.removeIgnoredAssets(['USDC']);
      expect(store.balances.eth['0xacc1'].assets.ETH.address.value).toEqual(bigNumberify(25000));
    });

    it('should handle filtering with case-sensitive asset names', () => {
      store.removeIgnoredAssets(['eth']); // lowercase
      expect(store.balances.eth['0xacc1'].assets).toHaveProperty('ETH');

      store.removeIgnoredAssets(['ETH']);
      expect(store.balances.eth['0xacc1'].assets).not.toHaveProperty('ETH');
    });
  });
});
