import type { OraclePriceEntry } from '@/modules/assets/prices/price-types';
import type { EventPriceUpdatePayload } from '@/modules/history/events/prices/use-event-price-update-trigger';
import { bigNumberify } from '@rotki/common';
import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { effectScope, ref, type Ref } from 'vue';
import { PriceOracle } from '@/modules/settings/types/price-oracle';
import { useEventPriceUpdateDialog } from './use-event-price-update-dialog';

const { currencySymbol, fetchExistingEntry, notifyError, notifyInfo, updatePrice } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return {
    currencySymbol: ref<string>('USD'),
    fetchExistingEntry: vi.fn(),
    notifyError: vi.fn(),
    notifyInfo: vi.fn(),
    updatePrice: vi.fn(),
  };
});

vi.mock('@/modules/history/events/prices/use-event-price-update', () => ({
  useEventPriceUpdate: (): Record<string, unknown> => ({ fetchExistingEntry, updatePrice }),
}));

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  useNotifications: (): Record<string, unknown> => ({ notifyError, notifyInfo }),
}));

vi.mock('@/modules/settings/use-setting', () => ({
  useSetting: (): typeof currencySymbol => currencySymbol,
}));

vi.mock('@/modules/core/common/logging/logging', () => ({
  getDefaultLogLevel: vi.fn(() => 'debug'),
  logger: { debug: vi.fn(), error: vi.fn(), info: vi.fn(), warn: vi.fn() },
  setLevel: vi.fn(),
}));

let scope: ReturnType<typeof effectScope>;

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (error: Error) => void } {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((accept, fail) => {
    resolve = accept;
    reject = fail;
  });
  return { promise, reject, resolve };
}

function oracleEntry(overrides: Partial<OraclePriceEntry> = {}): OraclePriceEntry {
  return {
    fromAsset: 'ETH',
    price: bigNumberify(1500),
    sourceType: 'cryptocompare',
    timestamp: 1700000000,
    toAsset: 'USD',
    ...overrides,
  };
}

function payload(): EventPriceUpdatePayload {
  return { asset: 'ETH', timestamp: 1700000000 };
}

async function dialog(
  model: Ref<EventPriceUpdatePayload | undefined>,
): Promise<ReturnType<typeof useEventPriceUpdateDialog>> {
  scope = effectScope();
  const api = scope.run(() => useEventPriceUpdateDialog(model))!;
  await flushPromises();
  return api;
}

describe('modules/history/events/prices/useEventPriceUpdateDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    fetchExistingEntry.mockResolvedValue(undefined);
    updatePrice.mockResolvedValue(undefined);
    set(currencySymbol, 'USD');
  });

  afterEach(() => {
    scope?.stop();
  });

  describe('opening on an event', () => {
    it('should read whatever price is already recorded', async () => {
      fetchExistingEntry.mockResolvedValue(oracleEntry());

      const { existingEntry, modelPrice } = await dialog(ref(payload()));

      expect(fetchExistingEntry).toHaveBeenCalledExactlyOnceWith('ETH', 'USD', 1700000000);
      expect(get(existingEntry)?.sourceType).toBe('cryptocompare');
      expect(get(modelPrice)).toBe('1500');
    });

    it('should default to overwriting the oracle when the recorded price came from one', async () => {
      fetchExistingEntry.mockResolvedValue(oracleEntry());

      const { modelMode, showModeChoice } = await dialog(ref(payload()));

      expect(get(modelMode)).toBe('oracle');
      expect(get(showModeChoice)).toBe(true);
    });

    it('should default to manual, offering no choice, when the recorded price was already manual', async () => {
      fetchExistingEntry.mockResolvedValue(oracleEntry({ sourceType: PriceOracle.MANUAL }));

      const { modelMode, showModeChoice } = await dialog(ref(payload()));

      expect(get(modelMode)).toBe('manual');
      expect(get(showModeChoice)).toBe(false);
    });

    it('should offer a manual correction for missing prices even when an unused oracle has an entry', async () => {
      fetchExistingEntry.mockResolvedValue(oracleEntry());
      const { modelMode, save, showModeChoice } = await dialog(ref({ ...payload(), preferManual: true }));

      expect(get(showModeChoice)).toBe(true);
      expect(get(modelMode)).toBe('manual');
      await save();
      expect(updatePrice).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ mode: 'manual', price: '1500' }));
    });

    it('should start empty and manual when nothing is recorded yet', async () => {
      const { modelMode, modelPrice, showModeChoice } = await dialog(ref(payload()));

      expect(get(modelPrice)).toBe('');
      expect(get(modelMode)).toBe('manual');
      expect(get(showModeChoice)).toBe(false);
    });

    it('should keep a failed read for the dialog to show instead of notifying', async () => {
      const failure = new Error('offline');
      fetchExistingEntry.mockRejectedValue(failure);

      const { existingEntry, loadError, loading } = await dialog(ref(payload()));

      expect(get(loadError)).toBe(failure);
      expect(notifyError).not.toHaveBeenCalled();
      expect(get(existingEntry)).toBeUndefined();
      expect(get(loading)).toBe(false);
    });

    it('should clear the failure once a retried read succeeds', async () => {
      fetchExistingEntry.mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce(undefined);
      const { loadError, retryLoad } = await dialog(ref(payload()));

      await retryLoad();

      expect(get(loadError)).toBeUndefined();
      expect(fetchExistingEntry).toHaveBeenCalledTimes(2);
    });

    it('should read nothing while no event is being priced', async () => {
      const { open } = await dialog(ref(undefined));

      expect(fetchExistingEntry).not.toHaveBeenCalled();
      expect(get(open)).toBe(false);
    });

    it('should ignore a late price from another row after the dialog reopens', async () => {
      const late = deferred<OraclePriceEntry>();
      fetchExistingEntry.mockReturnValueOnce(late.promise);
      const model = ref<EventPriceUpdatePayload | undefined>(payload());
      const { close, existingEntry, loading, modelPrice, save } = await dialog(model);
      expect(get(loading)).toBe(true);

      close();
      const current = { asset: 'BTC', timestamp: 1640995200123, toAsset: 'EUR' };
      set(model, current);
      await flushPromises();
      expect(get(loading)).toBe(false);
      expect(fetchExistingEntry).toHaveBeenLastCalledWith('BTC', 'EUR', 1640995200123);
      set(modelPrice, '38400');
      late.resolve(oracleEntry());
      await flushPromises();

      expect(get(existingEntry)).toBeUndefined();
      expect(get(modelPrice)).toBe('38400');
      await save();
      expect(updatePrice).toHaveBeenCalledExactlyOnceWith({
        existingEntry: undefined,
        fromAsset: 'BTC',
        mode: 'manual',
        price: '38400',
        timestampMs: 1640995200123,
        toAsset: 'EUR',
      });
    });

    it('should keep a second price pending when an earlier lookup fails late', async () => {
      const late = deferred<OraclePriceEntry>();
      const current = deferred<OraclePriceEntry>();
      fetchExistingEntry.mockReturnValueOnce(late.promise).mockReturnValueOnce(current.promise);
      const model = ref<EventPriceUpdatePayload | undefined>(payload());
      const { loadError, loading, modelPrice, save } = await dialog(model);
      set(model, { asset: 'BTC', timestamp: 1640995200123 });
      await flushPromises();
      late.reject(new Error('old price failed'));
      await flushPromises();

      expect(get(loadError)).toBeUndefined();
      expect(get(loading)).toBe(true);
      set(modelPrice, '17');
      await save();
      expect(updatePrice).not.toHaveBeenCalled();
      current.resolve(oracleEntry({ fromAsset: 'BTC', price: bigNumberify('40') }));
      await flushPromises();
      expect(get(loading)).toBe(false);
      expect(get(modelPrice)).toBe('40');
    });
  });

  describe('the price field', () => {
    it.each([
      ['0', false],
      ['-1', false],
      ['abc', false],
      ['0.5', true],
      ['1500', true],
    ])('should treat %s as valid=%s', async (value, valid) => {
      const { modelPrice, priceValid } = await dialog(ref(payload()));

      set(modelPrice, value);

      expect(get(priceValid)).toBe(valid);
    });

    it('should stay quiet until something has been typed', async () => {
      const { priceErrors } = await dialog(ref(payload()));

      expect(get(priceErrors)).toEqual([]);
    });

    it('should complain once an unusable price is typed', async () => {
      const { modelPrice, priceErrors } = await dialog(ref(payload()));

      set(modelPrice, '0');

      expect(get(priceErrors)).toEqual(['event_asset_price_update.price_error']);
    });
  });

  describe('saving', () => {
    it('should ignore repeat saves and prevent closing until the price has been written', async () => {
      const pending = deferred<void>();
      updatePrice.mockReturnValueOnce(pending.promise);
      const model = ref<EventPriceUpdatePayload | undefined>(payload());
      const { close, modelPrice, save } = await dialog(model);
      set(modelPrice, '1600');
      const first = save();
      const second = save();
      close();
      expect(get(model)).toEqual(payload());
      expect(updatePrice).toHaveBeenCalledOnce();
      pending.resolve();
      await Promise.all([first, second]);
      expect(get(model)).toBeUndefined();
      expect(notifyInfo).toHaveBeenCalledOnce();
    });

    it('should write the typed price against the event and close', async () => {
      const model = ref<EventPriceUpdatePayload | undefined>(payload());
      const { modelPrice, save } = await dialog(model);
      set(modelPrice, '1600');

      await save();

      expect(updatePrice).toHaveBeenCalledExactlyOnceWith({
        existingEntry: undefined,
        fromAsset: 'ETH',
        mode: 'manual',
        price: '1600',
        timestampMs: 1700000000,
        toAsset: 'USD',
      });
      expect(notifyInfo).toHaveBeenCalledOnce();
      expect(get(model)).toBeUndefined();
    });

    it('should write nothing when no event is being priced', async () => {
      const { save } = await dialog(ref(undefined));

      await save();

      expect(updatePrice).not.toHaveBeenCalled();
    });

    it('should write nothing when the price does not parse', async () => {
      const { modelPrice, save } = await dialog(ref(payload()));
      set(modelPrice, 'abc');

      await save();

      expect(updatePrice).not.toHaveBeenCalled();
    });

    it('should write nothing when the manual price is unchanged, avoiding a duplicate entry', async () => {
      fetchExistingEntry.mockResolvedValue(oracleEntry({ sourceType: PriceOracle.MANUAL }));
      const model = ref<EventPriceUpdatePayload | undefined>(payload());
      const { save } = await dialog(model);

      await save();

      expect(updatePrice).not.toHaveBeenCalled();
      expect(get(model)).toBeUndefined();
    });

    it('should write nothing when keeping the oracle price as it is', async () => {
      fetchExistingEntry.mockResolvedValue(oracleEntry());
      const { save } = await dialog(ref(payload()));

      await save();

      expect(updatePrice).not.toHaveBeenCalled();
    });

    it('should still write when the oracle price is being converted to a manual one', async () => {
      fetchExistingEntry.mockResolvedValue(oracleEntry());
      const { modelMode, save } = await dialog(ref(payload()));

      set(modelMode, 'manual');
      await save();

      expect(updatePrice).toHaveBeenCalledOnce();
      expect(updatePrice.mock.calls[0][0]).toMatchObject({ mode: 'manual', price: '1500' });
    });

    it('should write when the price itself changed', async () => {
      fetchExistingEntry.mockResolvedValue(oracleEntry({ sourceType: PriceOracle.MANUAL }));
      const { modelPrice, save } = await dialog(ref(payload()));

      set(modelPrice, '1600');
      await save();

      expect(updatePrice).toHaveBeenCalledOnce();
    });

    it('should keep a failed write for the dialog to show and stay open with the typed price', async () => {
      const failure = new Error('rejected');
      updatePrice.mockRejectedValue(failure);
      const model = ref<EventPriceUpdatePayload | undefined>(payload());
      const { modelPrice, save, saveError, saving } = await dialog(model);
      set(modelPrice, '1600');

      await save();

      expect(get(saveError)).toBe(failure);
      expect(notifyError).not.toHaveBeenCalled();
      expect(get(model)).toBeDefined();
      expect(get(modelPrice)).toBe('1600');
      expect(get(saving)).toBe(false);
    });

    it('should clear the failure when the next write starts', async () => {
      updatePrice.mockRejectedValueOnce(new Error('rejected')).mockResolvedValueOnce(undefined);
      const { modelPrice, save, saveError } = await dialog(ref(payload()));
      set(modelPrice, '1600');
      await save();

      await save();

      expect(get(saveError)).toBeUndefined();
    });

    it('should not reload and wipe the typed price when the display currency changes mid-save', async () => {
      let resolveSave!: () => void;
      updatePrice.mockImplementationOnce(async () => new Promise<void>((resolve) => {
        resolveSave = resolve;
      }));
      const model = ref<EventPriceUpdatePayload | undefined>(payload());
      const { loading, modelPrice, save } = await dialog(model);
      set(modelPrice, '1600');
      const savePromise = save();

      set(currencySymbol, 'EUR');
      await flushPromises();

      expect(fetchExistingEntry).toHaveBeenCalledOnce();
      expect(get(loading)).toBe(false);
      expect(get(modelPrice)).toBe('1600');

      resolveSave();
      await savePromise;
    });

    it('should reload the active currency entry when the display currency changes mid-save and the write fails', async () => {
      const pending = deferred<void>();
      const failure = new Error('rejected');
      fetchExistingEntry
        .mockResolvedValueOnce(oracleEntry({ price: bigNumberify(1500), sourceType: PriceOracle.MANUAL, toAsset: 'USD' }))
        .mockResolvedValueOnce(undefined);
      updatePrice.mockReturnValueOnce(pending.promise).mockResolvedValueOnce(undefined);

      const model = ref<EventPriceUpdatePayload | undefined>(payload());
      const { existingEntry, modelPrice, save, saveError } = await dialog(model);
      set(modelPrice, '1600');
      const savePromise = save();

      set(currencySymbol, 'EUR');
      await flushPromises();
      expect(fetchExistingEntry).toHaveBeenCalledOnce();

      pending.reject(failure);
      await savePromise;

      expect(get(saveError)).toBe(failure);
      expect(fetchExistingEntry).toHaveBeenCalledTimes(2);
      expect(fetchExistingEntry).toHaveBeenLastCalledWith('ETH', 'EUR', 1700000000);
      expect(get(existingEntry)).toBeUndefined();
      expect(get(modelPrice)).toBe('');

      set(modelPrice, '1500');
      await save();
      expect(updatePrice).toHaveBeenCalledTimes(2);
      expect(updatePrice).toHaveBeenLastCalledWith({
        existingEntry: undefined,
        fromAsset: 'ETH',
        mode: 'manual',
        price: '1500',
        timestampMs: 1700000000,
        toAsset: 'EUR',
      });
    });
  });

  describe('closing', () => {
    it('should drop the event without writing anything', async () => {
      const model = ref<EventPriceUpdatePayload | undefined>(payload());
      const { close, open } = await dialog(model);

      close();

      expect(get(model)).toBeUndefined();
      expect(get(open)).toBe(false);
      expect(updatePrice).not.toHaveBeenCalled();
    });
  });
});
