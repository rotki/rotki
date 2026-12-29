import type { useBackfillTask } from '@/modules/statistics/pricing/use-backfill-task';
import { bigNumberify, type HistoricalAssetPriceResponse, Zero } from '@rotki/common';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useCurrencies } from '@/modules/assets/amount-display/currencies';
import { useHistoricCachePriceStore } from '@/modules/assets/prices/use-historic-cache-price-store';
import { SECONDS_PER_DAY as DAY } from '@/modules/core/common/constraints';
import { TaskFailed } from '@/modules/core/tasks/task-result';
import { defaultGeneralSettings } from '@/modules/settings/factories';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { DAYS_PER_REQUEST } from '@/modules/statistics/pricing/backfill-plan';
import { usePriceSeriesStore } from '@/modules/statistics/pricing/use-price-series-store';
import HistoricalPriceGaps from './HistoricalPriceGaps.vue';

type Submit = ReturnType<typeof useBackfillTask>['submitBackfill'];

const { submitBackfill } = vi.hoisted(() => ({
  submitBackfill: vi.fn<Submit>(),
}));

vi.mock('@/modules/statistics/pricing/use-backfill-task', () => ({
  useBackfillTask: (): Record<string, unknown> => ({ submitBackfill }),
}));

const empty: HistoricalAssetPriceResponse = {
  failedPricesTimestamps: [],
  noPricesTimestamps: [],
  prices: {},
  rateLimitedPricesTimestamps: [],
};

async function startDelayedRequest(wrapper: VueWrapper): Promise<() => void> {
  let release!: () => void;
  submitBackfill.mockReturnValueOnce(new Promise((resolve) => {
    release = (): void => resolve(ok({
      ...empty,
      noPricesTimestamps: [3 * DAY],
      prices: { [DAY]: bigNumberify(7) },
      rateLimitedPricesTimestamps: [3 * DAY],
    }));
  }));
  await wrapper.get('[data-testid=history-prices-fetch]').trigger('click');
  expect(submitBackfill).toHaveBeenCalledOnce();
  return release;
}

async function open(days = [DAY, 3 * DAY]): Promise<VueWrapper> {
  const wrapper = mount(HistoricalPriceGaps, {
    global: {
      stubs: {
        AssetSelect: true,
        MissingDailyPrices: true,
        RuiDialog: { template: '<div><slot /></div>' },
      },
    },
    props: { missing: new Map([['BTC', days], ['ETH', [DAY]]]) },
  });
  await wrapper.get('[data-testid=history-prices-review]').trigger('click');
  return wrapper;
}

describe('historicalPriceGaps', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    submitBackfill.mockReset();
  });

  it('should ask only for the selected asset and missing dates after an explicit request', async () => {
    submitBackfill.mockResolvedValue(ok({ ...empty, rateLimitedPricesTimestamps: [DAY] }));
    const wrapper = await open();
    expect(submitBackfill).not.toHaveBeenCalled();
    await wrapper.get('[data-testid=history-prices-fetch]').trigger('click');
    await flushPromises();
    expect(submitBackfill).toHaveBeenCalledExactlyOnceWith({
      asset: 'BTC',
      excludeTimestamps: [2 * DAY],
      fromTimestamp: DAY,
      sameDay: true,
      toTimestamp: 4 * DAY - 1,
    });
    expect(wrapper.get('[role=status]').text()).toBe('historical_net_worth.rate_limited');
  });

  it('should pace long histories and stop requesting prices when leaving the chart', async () => {
    vi.useFakeTimers();
    try {
      submitBackfill.mockResolvedValue(ok(empty));
      const days = Array.from({ length: 2 * DAYS_PER_REQUEST + 1 }, (_, index) => (index + 1) * DAY);
      const wrapper = await open(days);
      await wrapper.get('[data-testid=history-prices-fetch]').trigger('click');
      await flushPromises();
      expect(submitBackfill).toHaveBeenCalledOnce();
      expect(submitBackfill).toHaveBeenCalledWith(expect.objectContaining({ toTimestamp: (DAYS_PER_REQUEST + 1) * DAY - 1 }));
      await vi.advanceTimersByTimeAsync(20000);
      expect(submitBackfill).toHaveBeenCalledTimes(2);
      wrapper.unmount();
      await vi.advanceTimersByTimeAsync(20000);
      expect(submitBackfill).toHaveBeenCalledTimes(2);
    }
    finally {
      vi.useRealTimers();
    }
  });

  it('should let users manually price the selected holding without sending it to oracles', async () => {
    const wrapper = await open();
    wrapper.getComponent({ name: 'AssetSelect' }).vm.$emit('update:model-value', 'ETH');
    await flushPromises();
    await wrapper.get('[data-testid=history-prices-manual]').trigger('click');
    expect(wrapper.getComponent({ name: 'MissingDailyPrices' }).props()).toMatchObject({ asset: 'ETH', days: [DAY] });
    expect(submitBackfill).not.toHaveBeenCalled();
  });

  it('should drop prices, failures and feedback from a closed dialog after reopening', async () => {
    const wrapper = await open();
    const release = await startDelayedRequest(wrapper);
    await wrapper.get('[data-testid=history-prices-close]').trigger('click');
    await wrapper.get('[data-testid=history-prices-review]').trigger('click');
    release();
    await flushPromises();

    expect(usePriceSeriesStore().dailyPrices).toEqual({});
    expect(useHistoricCachePriceStore().failedDailyPrices).toEqual({});
    expect(wrapper.find('[role=status]').exists()).toBe(false);
  });

  it('should close the review and discard its answer when the main currency changes', async () => {
    const wrapper = await open();
    const release = await startDelayedRequest(wrapper);
    const mainCurrency = useCurrencies().findCurrency('EUR');
    useSettingsRepo().updateGeneral({ ...defaultGeneralSettings(mainCurrency), mainCurrency });
    release();
    await flushPromises();

    expect(wrapper.find('[data-testid=history-prices-fetch]').exists()).toBe(false);
    expect(usePriceSeriesStore().dailyPrices).toEqual({});
    expect(useHistoricCachePriceStore().failedDailyPrices).toEqual({});
  });

  it('should preserve a manual zero and ignore failures from an older backfill', async () => {
    const wrapper = await open();
    const release = await startDelayedRequest(wrapper);
    const store = usePriceSeriesStore();
    const point = { price: Zero, time: DAY };
    store.invalidateDaily(DAY);
    store.addDailyPrices('BTC', [point]);
    release();
    await flushPromises();

    expect(store.dailyPrices.BTC).toEqual([point]);
    expect(useHistoricCachePriceStore().failedDailyPrices).toEqual({});
    expect(wrapper.find('[role=status]').exists()).toBe(false);
    expect(wrapper.get('[data-testid=history-prices-fetch]').attributes('disabled')).toBeUndefined();
  });

  it('should explain an unsuccessful lookup and keep manual pricing available', async () => {
    submitBackfill.mockResolvedValue(err(TaskFailed({ message: 'Price fetch failed' })));
    const wrapper = await open();
    await wrapper.get('[data-testid=history-prices-fetch]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[role=status]').text()).toBe('historical_net_worth.failed');
    expect(wrapper.get('[data-testid=history-prices-manual]').attributes('disabled')).toBeUndefined();
  });
});
