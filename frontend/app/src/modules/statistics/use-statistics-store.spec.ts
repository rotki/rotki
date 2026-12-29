import { type AssetBalanceWithPriceAndChains, BigNumber, PriceQuality } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { get } from '@vueuse/core';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useCurrencies } from '@/modules/assets/amount-display/currencies';
import { useAggregatedBalances } from '@/modules/balances/use-aggregated-balances';
import { defaultGeneralSettings } from '@/modules/settings/factories';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { useStatisticsStore } from './use-statistics-store';

let generalSettingsStore: ReturnType<typeof useSettingsRepo> | null = null;

/** USD-to-currency rates the mock serves, shared with the assertions so neither can drift. */
const JPY_RATE = 150;
const EUR_RATE = 0.9;

/** CHF stands for a currency whose rate has not loaded yet. */
function getExchangeRate(currency: string): BigNumber | undefined {
  if (currency === 'CHF')
    return undefined;
  if (currency === 'JPY')
    return new BigNumber(JPY_RATE);
  if (currency === 'EUR')
    return new BigNumber(EUR_RATE);
  return new BigNumber('1');
}

function createBalanceWithPrice(
  amount: string,
  asset: string,
  price: string,
): AssetBalanceWithPriceAndChains {
  const amountBN = new BigNumber(amount);
  const priceBN = new BigNumber(price);
  const usdValue = amountBN.multipliedBy(priceBN);
  const currency = generalSettingsStore ? generalSettingsStore.general.mainCurrency.tickerSymbol : 'USD';
  const rate = getExchangeRate(currency) ?? new BigNumber('1');
  const value = asset === currency ? amountBN : usdValue.multipliedBy(rate);

  return {
    amount: amountBN,
    asset,
    price: priceBN,
    value,
  };
}

vi.mock('@/modules/balances/use-aggregated-balances', () => ({
  useAggregatedBalances: vi.fn(() => ({
    getBalances: (): AssetBalanceWithPriceAndChains[] => [
      createBalanceWithPrice('10000', 'JPY', '0.01'),
      createBalanceWithPrice('2', 'ETH', '2000'),
      createBalanceWithPrice('0.5', 'BTC', '40000'),
    ],
    getLiabilities: (): AssetBalanceWithPriceAndChains[] => [
      createBalanceWithPrice('1000', 'USD', '1'),
    ],
  })),
}));

vi.mock('@/modules/assets/amount-display/use-number-scrambler', () => ({
  useNumberScrambler: vi.fn(({ value }) => value),
}));

vi.mock('@/modules/assets/prices/use-price-utils', () => ({
  usePriceUtils: (): { getExchangeRate: (currency: string, defaultValue?: BigNumber) => BigNumber | undefined } => ({
    getExchangeRate: (currency: string, defaultValue?: BigNumber): BigNumber | undefined => getExchangeRate(currency) ?? defaultValue,
  }),
}));

describe('useStatisticsStore', () => {
  let generalSettings: ReturnType<typeof useSettingsRepo>;
  let currencies: ReturnType<typeof useCurrencies>;

  /**
   * Switches the main currency, which the store reads only when it is created.
   *
   * @remarks
   * `defaultGeneralSettings` is reapplied alongside `mainCurrency` because it derives other
   * currency-dependent defaults, which would otherwise keep the previous currency's values.
   */
  function setMainCurrency(symbol: string): void {
    generalSettings.updateGeneral({
      ...defaultGeneralSettings(currencies.findCurrency(symbol)),
      mainCurrency: currencies.findCurrency(symbol),
    });
  }

  beforeEach(() => {
    setActivePinia(createPinia());

    generalSettings = useSettingsRepo();
    currencies = useCurrencies();
    generalSettingsStore = generalSettings;

    setMainCurrency('USD');
  });

  describe('calculateTotalValue with main currency handling', () => {
    it('should use amount directly for main currency assets and convert USD values for others', () => {
      setMainCurrency('JPY');

      const store = useStatisticsStore();
      const totalValue = get(store.totalNetWorth);

      const mainCurrencyAssetAtFaceValue = 10000;
      const assets = mainCurrencyAssetAtFaceValue + (4000 * JPY_RATE) + (20000 * JPY_RATE);
      const liabilities = 1000 * JPY_RATE;
      expect(totalValue.toNumber()).toBe(assets - liabilities);
    });

    it('should correctly calculate when USD is the main currency', () => {
      const store = useStatisticsStore();
      const totalValue = get(store.totalNetWorth);

      expect(totalValue.toNumber()).toBe((100 + 4000 + 20000) - 1000);
    });

    it('should correctly handle EUR as main currency', () => {
      setMainCurrency('EUR');

      const store = useStatisticsStore();
      const totalValue = get(store.totalNetWorth);

      const noAssetIsInTheMainCurrency = 100 + 4000 + 20000;
      const assets = noAssetIsInTheMainCurrency * EUR_RATE;
      const liabilities = 1000 * EUR_RATE;
      expect(totalValue.toNumber()).toBe(assets - liabilities);
    });

    it('should correctly handle when main currency appears in liabilities', async () => {
      const module = await import('@/modules/balances/use-aggregated-balances');
      // @ts-expect-error partial mock - only getBalances and getLiabilities are used by the store
      vi.mocked(module.useAggregatedBalances).mockImplementationOnce(() => ({
        getBalances: (): AssetBalanceWithPriceAndChains[] => [
          createBalanceWithPrice('2', 'ETH', '2000'),
        ],
        getLiabilities: (): AssetBalanceWithPriceAndChains[] => [
          createBalanceWithPrice('5000', 'JPY', '0.01'),
          createBalanceWithPrice('1000', 'USD', '1'),
        ],
      }));

      setMainCurrency('JPY');

      const store = useStatisticsStore();
      const totalValue = get(store.totalNetWorth);

      const assets = 4000 * JPY_RATE;
      const mainCurrencyLiabilityAtFaceValue = 5000;
      const liabilities = mainCurrencyLiabilityAtFaceValue + (1000 * JPY_RATE);
      expect(totalValue.toNumber()).toBe(assets - liabilities);
    });
  });

  describe('desktop tray change', () => {
    it.each([
      { balances: [0, -100, 100], delta: '180.00', live: 80, percentage: '180.00', up: true },
      { balances: [0, -100], delta: '-50.00', live: -150, percentage: '-50.00', up: false },
      { balances: [0, 0], delta: '0.00', live: 80, percentage: '-', up: undefined },
      { balances: [0, 100], delta: '-20.00', live: 80, percentage: '-20.00', up: false },
    ])('should compare $live with the first nonzero snapshot in $balances', ({ balances, delta, live, percentage, up }) => {
      vi.mocked(useAggregatedBalances).mockReturnValueOnce(createMock<ReturnType<typeof useAggregatedBalances>>({
        getBalances: () => [createBalanceWithPrice(String(Math.max(live, 0)), 'USD', '1')],
        getLiabilities: () => [createBalanceWithPrice(String(Math.max(-live, 0)), 'USD', '1')],
      }));
      const store = useStatisticsStore();
      const now = Math.floor(Date.now() / 1000);
      store.netValue = {
        data: balances.map(amount => new BigNumber(amount)),
        times: balances.map((_, index) => now - balances.length + index),
      };

      expect(store.overall).toMatchObject({ delta, percentage, up });
    });
  });

  describe('totalNetWorth', () => {
    it('should not double-apply exchange rate', () => {
      setMainCurrency('JPY');

      const store = useStatisticsStore();
      const totalValue = get(store.totalNetWorth);

      // Verify totalNetWorth equals calculateTotalValue without additional multiplication
      expect(totalValue.toNumber()).toBe(3460000);
    });

    it.each([
      'eip155:1/erc721:0xbD216513d74C8cf14cf4747E6AaA6420FF64ee9e/7',
      'eip155:137/erc721:0x8eF88E4c7CfbbaC1C163f7eddd4B578792201de6/11',
      'eip155:8453/erc721:0x84715977598247125C3D6E2e85370d1F6fDA1eaF/12',
      'eip155:10/erc721:0x416b433906b1B72FA758e166e239c43d68dC6F29/10',
      'eip155:8453/erc721:0x827922686190790b37229fd06084350E74485b72/9',
    ])('should count position %s once with either NFT setting', (position) => {
      const settingsStore = useSettingsRepo();
      settingsStore.updateFrontend({ nftsInNetValue: false });

      vi.mocked(useAggregatedBalances).mockReturnValueOnce(createMock<ReturnType<typeof useAggregatedBalances>>({
        getBalances: (): AssetBalanceWithPriceAndChains[] => [
          createBalanceWithPrice('1', 'ETH', '2000'),
          createBalanceWithPrice('1', 'eip155:1/erc721:0x827922686190790b37229fd06084350E74485b72/9', '500'),
          createBalanceWithPrice('1', 'solana/nft:SoL111111', '300'),
          createBalanceWithPrice('1', position, '700'),
        ],
        getLiabilities: (): AssetBalanceWithPriceAndChains[] => [],
      }));

      const store = useStatisticsStore();
      const totalValue = get(store.totalNetWorth);

      expect(totalValue.toNumber()).toBe(2700);
      expect(get(store.nftValue).toNumber()).toBe(800);
      settingsStore.updateFrontend({ nftsInNetValue: true });
      expect(get(store.totalNetWorth).toNumber()).toBe(3500);
    });
  });

  describe('nftValue', () => {
    it('should be the value of the held NFTs, which the net worth counts once', () => {
      vi.mocked(useAggregatedBalances).mockReturnValueOnce(createMock<ReturnType<typeof useAggregatedBalances>>({
        getBalances: (): AssetBalanceWithPriceAndChains[] => [
          createBalanceWithPrice('1', 'ETH', '2000'),
          createBalanceWithPrice('1', 'eip155:1/erc721:0x1234/1', '500'),
          createBalanceWithPrice('5', 'eip155:1/erc1155:0x1234/1', '10'),
        ],
        getLiabilities: (): AssetBalanceWithPriceAndChains[] => [],
      }));
      useSettingsRepo().updateFrontend({ nftsInNetValue: true });

      const store = useStatisticsStore();

      expect(store.nftValue.toNumber()).toBe(550);
      expect(store.totalNetWorth.toNumber()).toBe(2550);
    });
  });

  describe('getNetValue snapshotCount', () => {
    it('should return snapshotCount of 0 when there is no backend data', () => {
      const store = useStatisticsStore();
      const result = store.getNetValue(0);

      expect(result.snapshotCount).toBe(0);
      // Should still have 2 data points (synthetic zero + current balance)
      expect(result.data).toHaveLength(2);
    });

    it('should return snapshotCount matching the number of real backend data points', () => {
      const store = useStatisticsStore();
      const now = Math.floor(Date.now() / 1000);

      store.netValue = {
        data: [new BigNumber('1000'), new BigNumber('2000'), new BigNumber('3000')],
        times: [now - 300, now - 200, now - 100],
      };

      const result = store.getNetValue(0);

      // 3 real snapshots from the backend
      expect(result.snapshotCount).toBe(3);
      // Total should be 3 snapshots + 1 appended current balance
      expect(result.data).toHaveLength(4);
    });

    it('should exclude snapshots before startingDate from snapshotCount', () => {
      const store = useStatisticsStore();
      const now = Math.floor(Date.now() / 1000);

      store.netValue = {
        data: [new BigNumber('1000'), new BigNumber('2000'), new BigNumber('3000')],
        times: [now - 300, now - 200, now - 100],
      };

      const afterTheFirstTwoSnapshots = now - 150;
      const result = store.getNetValue(afterTheFirstTwoSnapshots);

      expect(result.snapshotCount).toBe(1);
      // 1 real snapshot + 1 appended current balance
      expect(result.data).toHaveLength(2);
    });
  });
  describe('getNetValue conversion', () => {
    const now = Math.floor(Date.now() / 1000);
    const times = [now - 300, now - 200, now - 100];

    function withSnapshots(): ReturnType<typeof useStatisticsStore> {
      const store = useStatisticsStore();
      store.netValue = { data: [new BigNumber('100'), new BigNumber('100'), new BigNumber('100')], times };
      return store;
    }

    it('should convert each snapshot at the rate of its own time', () => {
      setMainCurrency('EUR');
      const store = withSnapshots();
      store.setSnapshotRates(new Map([
        [times[0], { price: new BigNumber('0.8'), quality: PriceQuality.EXACT }],
        [times[1], { price: new BigNumber('0.85'), quality: PriceQuality.EXACT }],
        [times[2], { price: new BigNumber('0.95'), quality: PriceQuality.EXACT }],
      ]));

      const result = store.getNetValue(0);

      expect(result.data.slice(0, 3).map(value => value.toFixed())).toEqual(['80', '85', '95']);
      expect(result.estimated).toEqual([false, false, false, false]);
    });

    it('should mark a snapshot estimated when its rate is a stand-in or unknown', () => {
      setMainCurrency('EUR');
      const store = withSnapshots();
      store.setSnapshotRates(new Map([
        [times[0], { price: new BigNumber('0.8'), quality: PriceQuality.CARRIED, time: times[0] - 86_400 }],
        [times[1], { price: new BigNumber('0.85'), quality: PriceQuality.EXACT }],
      ]));

      const result = store.getNetValue(0);

      expect(result.data.slice(0, 3).map(value => value.toFixed())).toEqual(['80', '85', String(100 * EUR_RATE)]);
      expect(result.estimated).toEqual([true, false, true, false]);
      expect(result.rateTimes?.slice(0, 3)).toEqual([times[0] - 86_400, undefined, undefined]);
    });

    it('should leave out a snapshot it cannot convert yet rather than draw it in USD', () => {
      setMainCurrency('CHF');
      const store = withSnapshots();
      store.setSnapshotRates(new Map([[times[1], { price: new BigNumber('0.8'), quality: PriceQuality.EXACT }]]));

      const result = store.getNetValue(0);

      expect(result.times.slice(0, -1)).toEqual([times[1]]);
      expect(result.data[0].toFixed()).toBe('80');
      expect(result.snapshotCount).toBe(1);
    });

    it('should leave USD snapshots as they are', () => {
      const store = withSnapshots();
      store.setSnapshotRates(new Map([[times[0], { price: new BigNumber('2'), quality: PriceQuality.EXACT }]]));

      const result = store.getNetValue(0);

      expect(result.data.slice(0, 3).map(value => value.toFixed())).toEqual(['100', '100', '100']);
      expect(result.estimated).toEqual([false, false, false, false]);
    });
  });
});
