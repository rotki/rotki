import type { DailyNetWorth } from '@/modules/statistics/net-worth/daily-net-worth';
import { createSharedComposable, useEventListener, useTimeoutFn } from '@vueuse/core';
import { get } from '@vueuse/shared';
import { usePriceApi } from '@/modules/balances/api/use-price-api';
import { SECONDS_PER_DAY } from '@/modules/core/common/constraints';
import { millisecondsToSeconds } from '@/modules/core/common/data/date';
import { useSetting } from '@/modules/settings/use-setting';
import { usePriceSeriesStore } from '@/modules/statistics/pricing/use-price-series-store';

const PAIRS_PER_READ = 5000;

interface ReadOptions {
  current: () => boolean;
  preview?: () => void;
}

interface UseDailyPriceCacheReturn {
  read: (missing: DailyNetWorth['missing'], options: ReadOptions) => Promise<void>;
}

/** One cache read can cover several assets, even if each was held for only one day. */
export const useDailyPriceCache = createSharedComposable((): UseDailyPriceCacheReturn => {
  const { queryOnlyCacheHistoricalRates } = usePriceApi();
  const store = usePriceSeriesStore();
  const currency = useSetting('currencySymbol');
  let expiresAt = 0;
  const { start } = useTimeoutFn(scheduleExpiry, () => expiresAt - Date.now(), { immediate: false });

  function scheduleExpiry(): void {
    expiresAt = store.expirePartialDay(millisecondsToSeconds(Date.now())) * 1000;
    start();
  }

  scheduleExpiry();
  useEventListener('focus', scheduleExpiry);

  function* batches(missing: DailyNetWorth['missing']): Generator<string[][]> {
    let pairs: string[][] = [];
    for (const [asset, days] of missing) {
      for (const day of days) {
        if (store.isDailyRequested(asset, day))
          continue;
        pairs.push([asset, String(day)]);
        if (pairs.length === PAIRS_PER_READ) {
          yield pairs;
          pairs = [];
        }
      }
    }
    if (pairs.length > 0)
      yield pairs;
  }

  async function read(missing: DailyNetWorth['missing'], { current, preview }: ReadOptions): Promise<void> {
    const tickerSymbol = get(currency);
    let first = true;

    for (const pairs of batches(missing)) {
      const { assets } = await queryOnlyCacheHistoricalRates({
        assetsTimestamp: pairs,
        onlyCachePeriod: SECONDS_PER_DAY,
        sameDay: true,
        targetAsset: tickerSymbol,
      });
      if (!current())
        return;

      for (const [asset, quotes] of Object.entries(assets))
        store.addDailyPrices(asset, Object.entries(quotes).map(([time, price]) => ({ price, time: Number(time) })));

      store.markDailyRequested(pairs.filter(([asset, time]) => assets[asset]?.[time] === undefined));
      if (first && pairs.length === PAIRS_PER_READ) {
        preview?.();
        first = false;
      }
    }
  }

  return { read };
});
