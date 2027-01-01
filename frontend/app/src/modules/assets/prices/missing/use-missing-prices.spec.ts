import { bigNumberify } from '@rotki/common';
import { createCustomPinia } from '@test/utils/create-pinia';
import { flushPromises } from '@vue/test-utils';
import { get } from '@vueuse/shared';
import { setActivePinia } from 'pinia';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { type EffectScope, effectScope } from 'vue';
import { useMissingPrices } from '@/modules/assets/prices/missing/use-missing-prices';
import { AssetPriceResponse, type AssetPrices } from '@/modules/assets/prices/price-types';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import { useBalancePricesStore } from '@/modules/balances/use-balance-prices-store';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';

const assetsHadOraclePrice = vi.fn<(identifiers: string[]) => Promise<Record<string, boolean>>>();

vi.mock('@/modules/assets/api/use-asset-prices-api', () => ({
  useAssetPricesApi: (): Record<string, unknown> => ({ assetsHadOraclePrice }),
}));

function missing(): AssetPrices[string] {
  return { isManualPrice: false, oracle: 'blockchain', priceMissing: true, usdPrice: null, value: bigNumberify(0) };
}

let scope: EffectScope | undefined;

/** The shared instance lives as long as its scope, so each case starts from an empty cache. */
function missingPrices(): ReturnType<typeof useMissingPrices> {
  scope = effectScope();
  const result = scope.run(() => useMissingPrices());
  assert(result);
  return result;
}

describe('useMissingPrices', () => {
  beforeEach(() => {
    setActivePinia(createCustomPinia());
    useBalanceRefreshState().settleFirstLoad();
    assetsHadOraclePrice.mockReset();
    assetsHadOraclePrice.mockImplementation(async identifiers =>
      Object.fromEntries(identifiers.map(id => [id, true])));
  });

  afterEach(() => {
    scope?.stop();
  });

  it('should count nothing and ask nothing until the first balance load settles', async () => {
    const refreshState = useBalanceRefreshState();
    refreshState.reset();
    useBalancePricesStore().prices = { ETH: missing() };

    const { missingPricesCount } = missingPrices();
    await flushPromises();

    expect(get(missingPricesCount)).toBe(0);
    expect(assetsHadOraclePrice).not.toHaveBeenCalled();

    refreshState.settleFirstLoad();
    await flushPromises();

    expect(assetsHadOraclePrice).toHaveBeenCalledExactlyOnceWith(['ETH']);
    expect(get(missingPricesCount)).toBe(1);
  });

  it('should skip intentional zero prices even when another asset has lost its quote', async () => {
    const poap = 'eip155:100/erc721:0x22C1f6050E56d2876009903609a2cC3fEf83B415/7';
    useBalancePricesStore().prices = AssetPriceResponse.parse({
      assets: { [poap]: ['0', 12], ETH: ['0', 5] },
      oracles: { blockchain: 5, default: 12 },
      targetAsset: 'USD',
    });

    const { missingPriceIdentifiers } = missingPrices();
    await flushPromises();

    expect(assetsHadOraclePrice).toHaveBeenCalledExactlyOnceWith(['ETH']);
    expect(get(missingPriceIdentifiers)).toEqual(['ETH']);
  });

  it('should count only the assets an oracle priced before', async () => {
    assetsHadOraclePrice.mockResolvedValue({ ETH: true, FOO: false });
    useBalancePricesStore().prices = { ETH: missing(), FOO: missing() };

    const { missingPriceIdentifiers, missingPricesCount } = missingPrices();
    await flushPromises();

    expect(get(missingPricesCount)).toBe(1);
    expect(get(missingPriceIdentifiers)).toEqual(['ETH']);
  });

  it('should leave ignored assets out without asking about them', async () => {
    useAssetsStore().addIgnoredAsset('ETH');
    useBalancePricesStore().prices = { ETH: missing() };

    const { missingPricesCount } = missingPrices();
    await flushPromises();

    expect(get(missingPricesCount)).toBe(0);
    expect(assetsHadOraclePrice).not.toHaveBeenCalled();
  });

  it('should drop an asset once it is excluded from current valuation, keeping the others', async () => {
    useBalancePricesStore().prices = { BTC: missing(), ETH: missing() };

    const { missingPriceIdentifiers } = missingPrices();
    await flushPromises();
    expect(get(missingPriceIdentifiers)).toEqual(['BTC', 'ETH']);

    useAssetsStore().valuationExcludedAssets = ['ETH'];

    expect(get(missingPriceIdentifiers)).toEqual(['BTC']);
  });

  it('should ask about each asset once, and only about the newly seen ones', async () => {
    const store = useBalancePricesStore();
    store.prices = { ETH: missing() };

    const { missingPricesCount } = missingPrices();
    await flushPromises();

    expect(assetsHadOraclePrice).toHaveBeenCalledExactlyOnceWith(['ETH']);

    store.prices = { BTC: missing(), ETH: missing() };
    await flushPromises();

    expect(assetsHadOraclePrice).toHaveBeenCalledTimes(2);
    expect(assetsHadOraclePrice).toHaveBeenLastCalledWith(['BTC']);
    expect(get(missingPricesCount)).toBe(2);
  });

  it('should ask again about assets whose request failed, on the next price change', async () => {
    assetsHadOraclePrice.mockRejectedValueOnce(new Error('colibri is starting'));
    const store = useBalancePricesStore();
    store.prices = { ETH: missing() };

    const { missingPricesCount } = missingPrices();
    await flushPromises();
    expect(get(missingPricesCount)).toBe(0);

    store.prices = { BTC: missing(), ETH: missing() };
    await flushPromises();

    expect(assetsHadOraclePrice).toHaveBeenLastCalledWith(['BTC', 'ETH']);
    expect(get(missingPricesCount)).toBe(2);
  });
});
