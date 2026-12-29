import type { HistoricalPrice, HistoricalPriceFormPayload } from '@/modules/assets/prices/price-types';
import type { ProblemMessage } from '@/modules/core/notifications/problems/backend-problem-tree';
import { bigNumberify } from '@rotki/common';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h, ref } from 'vue';
import { useBackendProblemsStore } from '@/modules/core/notifications/problems/use-backend-problems-store';
import { PriceOracle } from '@/modules/settings/types/price-oracle';
import { usePriceSeriesStore } from '@/modules/statistics/pricing/use-price-series-store';
import { useHistoricPrices } from './use-historic-price-manager';

const addHistoricalPrice = vi.fn<() => Promise<boolean>>(async () => true);
const editHistoricalPrice = vi.fn<() => Promise<boolean>>(async () => true);
const deleteHistoricalPrice = vi.fn<() => Promise<boolean>>(async () => true);
const fetchHistoricalPrices = vi.fn<() => Promise<HistoricalPrice[]>>(async () => []);
const resetHistoricalPricesData = vi.fn();
const notifyError = vi.fn();
const notifyFailure = vi.fn();
vi.mock('@/modules/assets/api/use-asset-prices-api', () => ({
  useAssetPricesApi: (): Record<string, unknown> => ({
    addHistoricalPrice,
    deleteHistoricalPrice,
    editHistoricalPrice,
    fetchHistoricalPrices,
  }),
}));

vi.mock('@/modules/assets/prices/use-historic-price-cache', () => ({
  useHistoricPriceCache: (): Record<string, unknown> => ({ resetHistoricalPricesData }),
}));

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  useNotifications: (): Record<string, unknown> => ({ notifyError, notifyFailure }),
}));

const wrappers: VueWrapper[] = [];

function price(overrides: Partial<HistoricalPrice> = {}): HistoricalPrice {
  return {
    fromAsset: 'ETH',
    price: bigNumberify(1500),
    timestamp: 1700000000,
    toAsset: 'USD',
    ...overrides,
  };
}

function formPayload(overrides: Partial<HistoricalPriceFormPayload> = {}): HistoricalPriceFormPayload {
  return {
    fromAsset: 'ETH',
    price: '1500',
    sourceType: PriceOracle.MANUAL,
    timestamp: 1700000000,
    toAsset: 'USD',
    ...overrides,
  };
}

/** Mounts the manager as the price table does, or with `null` as the price form does, without a filter. */
function mountManager(
  filter: { fromAsset?: string; toAsset?: string } | null = {},
): ReturnType<typeof useHistoricPrices> {
  let captured: ReturnType<typeof useHistoricPrices> | undefined;
  let setupError: Error | undefined;
  const filterRef = ref<{ fromAsset?: string; toAsset?: string }>(filter ?? {});

  const Host = defineComponent({
    setup(): () => ReturnType<typeof h> {
      try {
        captured = useHistoricPrices(filter ? filterRef : undefined);
      }
      catch (error) {
        setupError = error instanceof Error ? error : new Error(String(error));
      }
      return (): ReturnType<typeof h> => h('div');
    },
  });

  wrappers.push(mount(Host));
  if (setupError)
    throw setupError;
  return captured!;
}

function fileMissingPrice(asset: string, timestamp: number): void {
  const source: ProblemMessage = {
    fields: { asset, timestamp },
    group: ['warning', 'price', null, asset],
    key: 'price',
    subject: null,
    value: `no price for ${asset}`,
    verbosity: 'warning',
  };
  useBackendProblemsStore().record({ at: new Date(), count: 1, identity: JSON.stringify(source.group), source });
}

describe('modules/assets/prices/useHistoricPrices', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    fetchHistoricalPrices.mockResolvedValue([]);
    addHistoricalPrice.mockResolvedValue(true);
    editHistoricalPrice.mockResolvedValue(true);
    deleteHistoricalPrice.mockResolvedValue(true);
  });

  afterEach(() => {
    while (wrappers.length > 0)
      wrappers.pop()?.unmount();
  });

  it('should invalidate daily valuations after successful manual edits and deletions', async () => {
    const manager = mountManager(null);
    const store = usePriceSeriesStore();
    const day = 1699920000;
    const point = { price: bigNumberify(5), time: day };
    store.addDailyPrices('ETH', [point]);
    await manager.save(formPayload({ price: '0' }), true);
    expect(store.dailyPrices.ETH).toEqual([]);

    store.addDailyPrices('ETH', [point]);
    await manager.deletePrice(price());
    expect(store.dailyPrices.ETH).toEqual([]);
  });

  describe('the initial load', () => {
    it('should fetch as soon as it mounts, without waiting for a caller', async () => {
      const rows = [price()];
      fetchHistoricalPrices.mockResolvedValue(rows);

      const { items } = mountManager();
      await flushPromises();

      expect(fetchHistoricalPrices).toHaveBeenCalledOnce();
      expect(get(items)).toEqual(rows);
    });

    it('should narrow the fetch to the filter it was given', async () => {
      mountManager({ fromAsset: 'ETH', toAsset: 'USD' });
      await flushPromises();

      expect(fetchHistoricalPrices).toHaveBeenCalledWith({ fromAsset: 'ETH', toAsset: 'USD' });
    });

    it('should ask for everything when the filter is empty', async () => {
      mountManager();
      await flushPromises();

      expect(fetchHistoricalPrices).toHaveBeenCalledWith({});
    });

    it('should load nothing for a caller without a filter, which only saves', async () => {
      mountManager(null);
      await flushPromises();

      expect(fetchHistoricalPrices).not.toHaveBeenCalled();
    });
  });

  describe('the loading flag', () => {
    it('should be raised for the duration of the fetch and lowered after it', async () => {
      let release: (rows: HistoricalPrice[]) => void = () => {};
      fetchHistoricalPrices.mockReturnValue(new Promise((resolve) => {
        release = resolve;
      }));

      const { loading } = mountManager();

      expect(get(loading)).toBe(true);
      release([]);
      await flushPromises();
      expect(get(loading)).toBe(false);
    });

    it('should be lowered again even when the fetch rejects', async () => {
      fetchHistoricalPrices.mockRejectedValue(new Error('offline'));

      const { loading } = mountManager();
      await flushPromises();

      expect(get(loading)).toBe(false);
    });
  });

  describe('a failed fetch', () => {
    it('should drop the previous rows and name the failure in the table, filing no notification', async () => {
      fetchHistoricalPrices.mockResolvedValue([price()]);
      const { emptyState, items, refresh } = mountManager();
      await flushPromises();

      fetchHistoricalPrices.mockRejectedValue(new Error('offline'));
      await refresh();

      expect(get(items)).toEqual([]);
      expect(get(emptyState)).toEqual({ description: 'offline', label: 'data_table.fetch_failed' });
      expect(notifyFailure).not.toHaveBeenCalled();
      expect(notifyError).not.toHaveBeenCalled();
    });
  });

  describe('refreshing', () => {
    it('should not touch the price cache for a plain refresh', async () => {
      const { refresh } = mountManager();
      await flushPromises();

      await refresh();

      expect(resetHistoricalPricesData).not.toHaveBeenCalled();
    });

    it('should invalidate the cache for the rows it just fetched when they changed', async () => {
      const rows = [price()];
      fetchHistoricalPrices.mockResolvedValue(rows);
      const { refresh } = mountManager();
      await flushPromises();

      await refresh({ modified: true });

      expect(resetHistoricalPricesData).toHaveBeenCalledWith(rows);
    });

    it('should also invalidate an entry that is no longer among the fetched rows', async () => {
      const removed = price({ fromAsset: 'BTC', timestamp: 1600000000 });
      const remaining = price();
      fetchHistoricalPrices.mockResolvedValue([remaining]);
      const { refresh } = mountManager();
      await flushPromises();

      await refresh({ additionalEntry: removed, modified: true });

      expect(resetHistoricalPricesData).toHaveBeenCalledWith([remaining, removed]);
    });

    it('should ignore an additional entry when nothing was modified', async () => {
      const { refresh } = mountManager();
      await flushPromises();

      await refresh({ additionalEntry: price() });

      expect(resetHistoricalPricesData).not.toHaveBeenCalled();
    });

    it('should refetch when the filter changes', async () => {
      const filter = ref({ fromAsset: 'ETH', toAsset: 'USD' });
      let captured: ReturnType<typeof useHistoricPrices> | undefined;
      const Host = defineComponent({
        setup(): () => ReturnType<typeof h> {
          captured = useHistoricPrices(filter);
          return (): ReturnType<typeof h> => h('div');
        },
      });
      wrappers.push(mount(Host));
      await flushPromises();
      expect(captured).toBeDefined();

      set(filter, { fromAsset: 'BTC', toAsset: 'USD' });
      await flushPromises();

      expect(fetchHistoricalPrices).toHaveBeenLastCalledWith({ fromAsset: 'BTC', toAsset: 'USD' });
      expect(fetchHistoricalPrices).toHaveBeenCalledTimes(2);
    });
  });

  describe('saving', () => {
    it('should add when it is not an update', async () => {
      const { save } = mountManager();
      await flushPromises();

      const saved = await save(formPayload(), false);

      expect(addHistoricalPrice).toHaveBeenCalledWith(formPayload());
      expect(editHistoricalPrice).not.toHaveBeenCalled();
      expect(saved).toEqual(ok(true));
    });

    it('should edit when it is an update', async () => {
      const { save } = mountManager();
      await flushPromises();

      const saved = await save(formPayload(), true);

      expect(editHistoricalPrice).toHaveBeenCalledWith(formPayload());
      expect(addHistoricalPrice).not.toHaveBeenCalled();
      expect(saved).toEqual(ok(true));
    });

    it('should clear the drawer\'s missing-price item for the asset it saved, and no other asset\'s', async () => {
      fileMissingPrice('ETH', 1700000000);
      fileMissingPrice('BTC', 1690000000);
      const { save } = mountManager();
      await flushPromises();

      await save(formPayload({ fromAsset: 'ETH', timestamp: 1700000000 }), false);

      const [problem] = useBackendProblemsStore().problems;
      expect(problem.items.map(item => item.source.fields)).toEqual([{ asset: 'BTC', timestamp: 1690000000 }]);
    });

    it('should keep the missing-price item when the price is saved for another time', async () => {
      fileMissingPrice('ETH', 1700000000);
      const { save } = mountManager();
      await flushPromises();

      await save(formPayload({ fromAsset: 'ETH', timestamp: 1600000000 }), false);

      expect(useBackendProblemsStore().problems[0].items).toHaveLength(1);
    });

    it('should keep the missing-price item when the backend refuses the price', async () => {
      addHistoricalPrice.mockResolvedValue(false);
      fileMissingPrice('ETH', 1700000000);
      const { save } = mountManager();
      await flushPromises();

      await save(formPayload({ fromAsset: 'ETH', timestamp: 1700000000 }), false);

      expect(useBackendProblemsStore().problems).toHaveLength(1);
    });

    it('should pass a refusal from the backend straight back to the caller', async () => {
      addHistoricalPrice.mockResolvedValue(false);
      const { save } = mountManager();
      await flushPromises();

      expect(await save(formPayload(), false)).toEqual(ok(false));
    });

    it('should hand a failed save back for the open form to name, instead of a message', async () => {
      const failure = new Error('rejected');
      addHistoricalPrice.mockRejectedValue(failure);
      const { save } = mountManager();
      await flushPromises();

      const saved = await save(formPayload(), false);

      expect(saved).toEqual(err(failure));
      expect(notifyError).not.toHaveBeenCalled();
    });
  });

  describe('deleting', () => {
    it('should send the pair and timestamp as a manual price, without the price itself', async () => {
      const { deletePrice } = mountManager();
      await flushPromises();

      await deletePrice(price());

      expect(deleteHistoricalPrice).toHaveBeenCalledWith({
        fromAsset: 'ETH',
        sourceType: PriceOracle.MANUAL,
        timestamp: 1700000000,
        toAsset: 'USD',
      });
    });

    it('should invalidate the deleted entry, which the refetch can no longer report', async () => {
      const deleted = price();
      const { deletePrice } = mountManager();
      await flushPromises();
      fetchHistoricalPrices.mockResolvedValue([]);

      await deletePrice(deleted);

      expect(resetHistoricalPricesData).toHaveBeenCalledWith([deleted]);
    });

    it('should notify and not refetch when the delete fails', async () => {
      deleteHistoricalPrice.mockRejectedValue(new Error('locked'));
      const { deletePrice } = mountManager();
      await flushPromises();
      fetchHistoricalPrices.mockClear();

      await deletePrice(price());

      expect(notifyError).toHaveBeenCalledOnce();
      expect(fetchHistoricalPrices).not.toHaveBeenCalled();
      expect(resetHistoricalPricesData).not.toHaveBeenCalled();
    });
  });
});
