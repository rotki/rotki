import type { useBackfillTask } from '@/modules/statistics/pricing/use-backfill-task';
import { bigNumberify } from '@rotki/common';
import { server } from '@test/setup-files/server';
import { withSetup } from '@test/utils/with-setup';
import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { http, HttpResponse } from 'msw';
import { createPinia, setActivePinia } from 'pinia';
import { ok } from 'plainfp/result';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, ref } from 'vue';
import { useCurrencies } from '@/modules/assets/amount-display/currencies';
import { SECONDS_PER_DAY as DAY } from '@/modules/core/common/constraints';
import { endSession } from '@/modules/core/session/session-lifecycle';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useHistoryStore } from '@/modules/history/use-history-store';
import { defaultGeneralSettings } from '@/modules/settings/factories';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { useBackfillRequests } from '@/modules/statistics/pricing/use-backfill-requests';
import { usePriceSeriesStore } from '@/modules/statistics/pricing/use-price-series-store';
import { useHistoricalNetWorth } from './use-historical-net-worth';

vi.unmock('@/modules/balances/api/use-price-api');

const { submitBackfill } = vi.hoisted(() => ({
  submitBackfill: vi.fn<ReturnType<typeof useBackfillTask>['submitBackfill']>(),
}));

vi.mock('@/modules/statistics/pricing/use-backfill-task', () => ({
  useBackfillTask: (): Record<string, unknown> => ({ submitBackfill }),
}));

const historyUrl = `${process.env.VITE_BACKEND_URL}/api/1/balances/historical/netvalue`;
const priceUrl = `${process.env.VITE_BACKEND_URL}/api/1/assets/prices/historical`;
const TODAY = 20_000 * DAY;
const NOW = TODAY + 12_345;
const status = { liability_assets: [], processing_required: false, processing_stops: 0, stale: false };

function setCurrency(symbol: string): void {
  const mainCurrency = useCurrencies().findCurrency(symbol);
  useSettingsRepo().updateGeneral({ ...defaultGeneralSettings(mainCurrency), mainCurrency });
}

describe('useHistoricalNetWorth', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW * 1000);
    setActivePinia(createPinia());
    setCurrency('USD');
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('should request sparse balances and batch only held days in the local cache when enabled', async () => {
    const historyQueries: unknown[] = [];
    const priceQueries: unknown[] = [];
    server.use(
      http.post(historyUrl, async ({ request }) => {
        historyQueries.push(await request.json());
        return HttpResponse.json({
          message: '',
          result: {
            ...status,
            processing_stops: 1,
            times: [TODAY - DAY, TODAY],
            values: [{ BTC: '2', test_coin: '3' }, { BTC: '0' }],
          },
        });
      }),
      http.post(priceUrl, async ({ request }) => {
        priceQueries.push(await request.json());
        return HttpResponse.json({
          message: '',
          result: { assets: { test_coin: { [TODAY]: '2' } }, target_asset: 'USD' },
        });
      }),
    );

    const enabled = ref<boolean>(false);
    const { result } = withSetup(() => useHistoricalNetWorth(enabled, TODAY - DAY + 600));
    await flushPromises();
    expect(historyQueries).toEqual([]);

    set(enabled, true);
    await nextTick();
    expect(get(result.loading)).toBe(true);
    await vi.waitFor(() => expect(get(result.loading)).toBe(false));

    expect(historyQueries).toEqual([{ changes_only: true, from_timestamp: TODAY - DAY, to_timestamp: NOW }]);
    expect(priceQueries).toEqual([{
      assets_timestamp: [['BTC', String(TODAY - DAY)], ['test_coin', String(TODAY - DAY)], ['test_coin', String(TODAY)]],
      only_cache_period: DAY,
      same_day: true,
      target_asset: 'USD',
    }]);
    expect(get(result.chartData)).toEqual({
      data: [bigNumberify(0), bigNumberify(6)],
      estimated: [false, false],
      historical: true,
      missingValues: [true, false],
      snapshotCount: 0,
      times: [TODAY - DAY, TODAY],
    });
    expect(get(result.incomplete)).toBe(true);

    usePriceSeriesStore().addDailyPrices('BTC', [{ price: bigNumberify(5), time: TODAY - DAY }]);
    await nextTick();
    expect(get(result.chartData).data[0].toFixed()).toBe('10');
    expect(get(result.missing)).toEqual(new Map([['test_coin', [TODAY - DAY]]]));
    await result.refresh();
    expect(priceQueries).toHaveLength(2);
    expect(priceQueries[1]).toEqual(priceQueries[0]);
    expect(get(result.chartData).missingValues).toEqual([true, false]);
  });

  it('should revalidate a priced day on refresh and preserve a confirmed zero until deleted', async () => {
    const prices = ['5', '0', undefined];
    server.use(
      http.post(historyUrl, () => HttpResponse.json({
        message: '',
        result: { ...status, times: [TODAY], values: [{ ETH: '2' }] },
      })),
      http.post(priceUrl, () => {
        const value = prices.shift();
        return HttpResponse.json({
          message: '',
          result: { assets: value === undefined ? {} : { ETH: { [TODAY]: value } }, target_asset: 'USD' },
        });
      }),
    );

    const { result } = withSetup(() => useHistoricalNetWorth(true, TODAY));
    await vi.waitFor(() => expect(get(result.loading)).toBe(false));
    expect(get(result.chartData).data[0].toFixed()).toBe('10');
    await result.refresh();
    expect(get(result.chartData).data[0].isZero()).toBe(true);
    expect(get(result.missing).size).toBe(0);
    expect(get(result.chartData).missingValues).toEqual([false]);
    await result.refresh();
    expect(get(result.missing).get('ETH')).toEqual([TODAY]);
    expect(get(result.chartData).missingValues).toEqual([true]);
  });

  it('should re-read only invalidated days, including previously missing prices', async () => {
    const requested: string[][][] = [];
    server.use(
      http.post(historyUrl, () => HttpResponse.json({
        message: '',
        result: { ...status, times: [TODAY - DAY], values: [{ ETH: '2', ETH2: '1' }] },
      })),
      http.post<never, { assets_timestamp: string[][] }>(priceUrl, async ({ request }) => {
        requested.push((await request.json()).assets_timestamp);
        const assets = requested.length === 1
          ? { ETH: { [TODAY - DAY]: '1', [TODAY]: '2' } }
          : { ETH: { [TODAY]: '3' }, ETH2: { [TODAY]: '3' } };
        return HttpResponse.json({ message: '', result: { assets, target_asset: 'USD' } });
      }),
    );

    const { result } = withSetup(() => useHistoricalNetWorth(true, TODAY - DAY));
    await vi.waitFor(() => expect(get(result.loading)).toBe(false));
    expect(get(result.chartData).data.map(point => point.toFixed())).toEqual(['2', '4']);
    usePriceSeriesStore().invalidateDaily(TODAY + 123);
    await vi.waitFor(() => expect(get(result.chartData).data.map(point => point.toFixed())).toEqual(['2', '9']));
    expect(requested[1]).toEqual([['ETH', String(TODAY)], ['ETH2', String(TODAY)]]);
  });

  it('should recheck same-day gaps and replace fallback quotes after fetching an underlying price', async () => {
    const requested: string[][][] = [];
    const wrapped = 'eip155:42161/erc20:0x82aF49447D8a07e3bd95BD0d56f35241523fBab1';
    const history = vi.fn(() => HttpResponse.json({
      message: '',
      result: { ...status, times: [TODAY - DAY], values: [{ ETH: '2', ETH2: '1', LP: '1', [wrapped]: '1' }] },
    }));
    server.use(
      http.post(historyUrl, history),
      http.post<never, { assets_timestamp: string[][] }>(priceUrl, async ({ request }) => {
        const pairs = (await request.json()).assets_timestamp;
        requested.push(pairs);
        const assets = requested.length === 1
          ? { [wrapped]: { [TODAY - DAY]: '4', [TODAY]: '5' } }
          : Object.fromEntries(pairs.filter(([asset]) => asset !== 'LP').map(([asset, day]) => [asset, { [day]: '3' }]));
        return HttpResponse.json({ message: '', result: { assets, target_asset: 'USD' } });
      }),
    );
    const { result } = withSetup(() => ({ ...useHistoricalNetWorth(true, TODAY - DAY), ...useBackfillRequests() }));
    await vi.waitFor(() => expect(get(result.loading)).toBe(false));
    expect(get(result.chartData).data[1].toFixed()).toBe('5');
    submitBackfill.mockResolvedValueOnce(ok({
      failedPricesTimestamps: [],
      noPricesTimestamps: [TODAY - DAY],
      prices: { [TODAY]: bigNumberify(3) },
      rateLimitedPricesTimestamps: [],
    }));

    await result.runRequest({ asset: 'ETH', excludeTimestamps: [], fromTimestamp: TODAY - DAY, sameDay: true, toTimestamp: TODAY + DAY - 1 });
    await vi.waitFor(() => expect(get(result.chartData).data.map(point => point.toFixed())).toEqual(['4', '12']));
    await flushPromises();

    expect(requested.slice(1)).toEqual([[['ETH2', String(TODAY)], ['LP', String(TODAY)], [wrapped, String(TODAY)]]]);
    expect(history).toHaveBeenCalledOnce();
    expect(get(result.missing).get('LP')).toEqual([TODAY - DAY, TODAY]);
    expect(usePriceSeriesStore().isDailyRequested('LP', TODAY)).toBe(true);
    expect(submitBackfill).toHaveBeenCalledOnce();
  });

  async function beforeMidnight(secondsBefore = 1): Promise<{
    requested: string[][][];
    result: ReturnType<typeof useHistoricalNetWorth>;
    unmount: () => void;
  }> {
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout'] });
    vi.setSystemTime((TODAY + DAY - secondsBefore) * 1000);
    const requested: string[][][] = [];
    server.use(
      http.post(historyUrl, () => HttpResponse.json({
        message: '',
        result: { ...status, times: [TODAY - DAY], values: [{ LP: '2' }] },
      })),
      http.post<never, { assets_timestamp: string[][] }>(priceUrl, async ({ request }) => {
        requested.push((await request.json()).assets_timestamp);
        const prices = requested.length === 1
          ? { [TODAY - DAY]: '1', [TODAY]: '2' }
          : { [TODAY]: '4', [TODAY + DAY]: '5' };
        return HttpResponse.json({ message: '', result: { assets: { LP: prices }, target_asset: 'USD' } });
      }),
    );
    const { result, wrapper } = withSetup(() => useHistoricalNetWorth(true, TODAY - DAY));
    await vi.waitFor(() => expect(get(result.loading)).toBe(false));
    expect(get(result.chartData).data.map(point => point.toFixed())).toEqual(['2', '4']);
    return { requested, result, unmount: () => wrapper.unmount() };
  }

  it('should replace partial prices with closing prices at UTC midnight while open', async () => {
    const { requested, result } = await beforeMidnight();
    await vi.advanceTimersByTimeAsync(1000);

    await vi.waitFor(() => expect(get(result.chartData).data.map(point => point.toFixed())).toEqual(['2', '8', '10']));
    expect(requested.slice(1)).toEqual([[['LP', String(TODAY)], ['LP', String(TODAY + DAY)]]]);
  });

  it('should revalidate after sleeping through midnight before the timer resumes', async () => {
    const { requested, result } = await beforeMidnight(60);
    vi.setSystemTime((TODAY + DAY + 600) * 1000);
    window.dispatchEvent(new Event('focus'));

    await vi.waitFor(() => expect(get(result.chartData).data.map(point => point.toFixed())).toEqual(['2', '8', '10']));
    expect(requested.slice(1)).toEqual([[['LP', String(TODAY)], ['LP', String(TODAY + DAY)]]]);
  });

  it('should revalidate the last partial day when reopening after UTC midnight', async () => {
    const { requested, unmount } = await beforeMidnight();
    unmount();
    await vi.advanceTimersByTimeAsync(1000);
    const { result } = withSetup(() => useHistoricalNetWorth(true, TODAY - DAY));

    await vi.waitFor(() => expect(get(result.chartData).data.map(point => point.toFixed())).toEqual(['2', '8', '10']));
    expect(requested.slice(1)).toEqual([[['LP', String(TODAY)], ['LP', String(TODAY + DAY)]]]);
  });

  it('should expire intraday position prices and misses after five minutes while keeping prior closes', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout'] });
    vi.setSystemTime(NOW * 1000);
    const requested: string[][][] = [];
    const history = vi.fn(() => HttpResponse.json({
      message: '',
      result: { ...status, times: [TODAY - DAY], values: [{ LP: '2', POOL: '3' }] },
    }));
    server.use(
      http.post(historyUrl, history),
      http.post<never, { assets_timestamp: string[][] }>(priceUrl, async ({ request }) => {
        requested.push((await request.json()).assets_timestamp);
        const assets = requested.length === 1
          ? { LP: { [TODAY - DAY]: '1', [TODAY]: '2' } }
          : { POOL: { [TODAY]: '7' } };
        return HttpResponse.json({ message: '', result: { assets, target_asset: 'USD' } });
      }),
    );

    const { result } = withSetup(() => useHistoricalNetWorth(true, TODAY - DAY));
    await vi.waitFor(() => expect(get(result.loading)).toBe(false));
    expect(get(result.chartData).data.map(point => point.toFixed())).toEqual(['2', '4']);
    await vi.advanceTimersByTimeAsync(300_000);
    await vi.waitFor(() => expect(get(result.chartData).data.map(point => point.toFixed())).toEqual(['2', '21']));
    expect(requested).toHaveLength(2);
    expect(requested[1]).toHaveLength(2);
    expect(requested[1]).toContainEqual(['LP', String(TODAY)]);
    expect(requested[1]).toContainEqual(['POOL', String(TODAY)]);
    expect(get(result.missing).get('LP')).toEqual([TODAY]);
    expect(history).toHaveBeenCalledOnce();
  });

  it('should preview a large range after the first batch and withhold missing days until the last batch', async () => {
    const start = TODAY - 5000 * DAY;
    const sizes: number[] = [];
    let release!: () => void;
    const pending = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post(historyUrl, () => HttpResponse.json({
        message: '',
        result: { ...status, times: [start], values: [{ BTC: '2' }] },
      })),
      http.post<never, { assets_timestamp: string[][] }>(priceUrl, async ({ request }) => {
        const { assets_timestamp: pairs } = await request.json();
        sizes.push(pairs.length);
        if (sizes.length === 2)
          await pending;
        return HttpResponse.json({
          message: '',
          result: { assets: { BTC: { [pairs[0][1]]: '5' } }, target_asset: 'USD' },
        });
      }),
    );

    const { result } = withSetup(() => useHistoricalNetWorth(true, start));
    await vi.waitFor(() => expect(sizes).toEqual([5000, 1]));
    expect(get(result.loading)).toBe(true);
    expect(get(result.chartData).data[0].toFixed()).toBe('10');
    expect(get(result.missing).size).toBe(0);
    release();
    await vi.waitFor(() => expect(get(result.loading)).toBe(false));
    expect(get(result.chartData).data.at(-1)?.toFixed()).toBe('10');
    expect(get(result.missing).get('BTC')).toHaveLength(4999);
  });

  it('should price fiat in crypto in one daily cache read and clear the graph on logout', async () => {
    const targets: string[] = [];
    setCurrency('ETH');
    const store = usePriceSeriesStore();
    const nearby = { price: bigNumberify(2), time: TODAY };
    store.addPrices('USD', [nearby]);
    server.use(
      http.post(historyUrl, () => HttpResponse.json({
        message: '',
        result: { ...status, times: [TODAY], values: [{ EUR: '10', USD: '1000' }] },
      })),
      http.post<never, { target_asset: string }>(priceUrl, async ({ request }) => {
        const { target_asset: target } = await request.json();
        targets.push(target);
        return HttpResponse.json({
          message: '',
          result: { assets: { USD: { [TODAY]: '0.0005' } }, target_asset: target },
        });
      }),
    );

    const { result } = withSetup(() => useHistoricalNetWorth(true, TODAY));
    await vi.waitFor(() => expect(get(result.loading)).toBe(false));
    expect(get(result.chartData).data[0].toFixed()).toBe('0.5');
    store.addPrices('USD', [nearby]);
    await nextTick();
    expect(get(result.chartData).data[0].toFixed()).toBe('0.5');
    expect(targets).toEqual(['ETH']);
    endSession();
    await nextTick();
    expect(get(result.chartData).times).toEqual([]);
  });

  it('should drop in-flight quotes for the previous currency and reprice in the new currency', async () => {
    const queried: string[] = [];
    let release!: () => void;
    const pending = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post(historyUrl, () => HttpResponse.json({
        message: '',
        result: { ...status, times: [TODAY], values: [{ ETH: '2' }] },
      })),
      http.post<never, { target_asset: string }>(priceUrl, async ({ request }) => {
        const { target_asset: target } = await request.json();
        queried.push(target);
        if (target === 'USD')
          await pending;
        return HttpResponse.json({
          message: '',
          result: { assets: { ETH: { [TODAY]: target === 'USD' ? '2000' : '1700' } }, target_asset: target },
        });
      }),
    );

    const { result } = withSetup(() => useHistoricalNetWorth(true, TODAY));
    await vi.waitFor(() => expect(queried).toEqual(['USD']));
    setCurrency('EUR');
    await vi.waitFor(() => expect(get(result.loading)).toBe(false));
    expect(queried).toEqual(['USD', 'EUR']);
    release();
    await flushPromises();
    expect(get(result.chartData).data[0].toFixed()).toBe('3400');
    expect(usePriceSeriesStore().dailyPrices.ETH[0].price.toFixed()).toBe('1700');
  });

  it('should reload on a range change, an edit and completed processing, exposing an error until retry', async () => {
    let calls = 0;
    server.use(http.post(historyUrl, () => {
      calls++;
      if (calls === 1)
        return HttpResponse.json({ message: 'History unavailable', result: null });

      return HttpResponse.json({
        message: '',
        result: { ...status, stale: calls === 4, times: [TODAY], values: [{ USD: String(calls) }] },
      });
    }));

    const start = ref<number>(TODAY - DAY);
    const { result } = withSetup(() => useHistoricalNetWorth(true, start));
    await vi.waitFor(() => expect(get(result.error)).toContain('History unavailable'));
    await result.refresh();
    expect(get(result.error)).toBeUndefined();
    expect(get(result.chartData).data[0].toFixed()).toBe('2');

    set(start, TODAY);
    await vi.waitFor(() => expect(get(result.chartData).data[0]?.toFixed()).toBe('3'));
    useHistoryStore().signalEventsModified();
    await vi.waitFor(() => expect(get(result.incomplete)).toBe(true));
    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await vi.waitFor(() => expect(get(result.chartData).data[0]?.toFixed()).toBe('5'));
    expect(get(result.incomplete)).toBe(false);
  });
});
