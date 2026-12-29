import { bigNumberify } from '@rotki/common';
import { describe, expect, it } from 'vitest';
import { SECONDS_PER_DAY as DAY } from '@/modules/core/common/constraints';
import { createDailyValuation } from './daily-net-worth';
import { HistoricalNetValue } from './historical-net-value';

const base = {
  liabilityAssets: [],
  processingRequired: false,
  processingStops: 0,
  stale: false,
};

describe('daily net worth', () => {
  it('should carry balances on quiet days, close at zero, and restart at the new absolute amount', () => {
    const history = HistoricalNetValue.parse({
      ...base,
      times: [DAY, 3 * DAY, 5 * DAY],
      values: [{ BTC: '2' }, { BTC: '0' }, { BTC: '3' }],
    });
    const daily = createDailyValuation(history, 'USD', 6 * DAY);
    expect(daily.update({}).missing.get('BTC')).toEqual([DAY, 2 * DAY, 5 * DAY, 6 * DAY]);

    const { chartData, missing } = daily.update({
      BTC: [1, 2, 5, 6].map(day => ({ price: bigNumberify(day), time: day * DAY })),
    });
    expect(chartData.data.map(value => value.toFixed())).toEqual(['2', '4', '0', '0', '15', '18']);
    expect(chartData.times).toEqual([DAY, 2 * DAY, 3 * DAY, 4 * DAY, 5 * DAY, 6 * DAY]);
    expect(chartData.missingValues).toEqual([false, false, false, false, false, false]);
    expect(missing.size).toBe(0);
  });

  it('should distinguish missing, partly priced, and fully valued holdings and replace changed prices', () => {
    const history = HistoricalNetValue.parse({
      ...base,
      liabilityAssets: ['DEBT'],
      times: [DAY, 2 * DAY],
      values: [{ ETH: '2' }, { DEBT: '0.25', USD: '1' }],
    });
    const daily = createDailyValuation(history, 'USD', 2 * DAY);
    const ETH = [{ price: bigNumberify(10), time: 2 * DAY }];
    const partial = daily.update({ ETH });

    expect(partial.missing).toEqual(new Map([['ETH', [DAY]], ['DEBT', [2 * DAY]]]));
    expect(partial.chartData.data.map(value => value.toFixed())).toEqual(['0', '21']);
    expect(partial.chartData.missingValues).toEqual([true, false]);
    expect(partial.chartData.estimated).toEqual([false, true]);

    const DEBT = [{ price: bigNumberify(4), time: 2 * DAY }];
    const updated = daily.update({ DEBT, ETH });
    expect(updated.chartData.data[1].toFixed()).toBe('20');
    expect(updated.chartData.estimated).toEqual([false, false]);
    expect(daily.update({ DEBT, ETH, OTHER: [] })).toBe(updated);

    expect(daily.update({ DEBT, ETH: [{ price: bigNumberify(6), time: DAY }] }).chartData.data.map(value => value.toFixed()))
      .toEqual(['12', '0']);
    expect(partial.chartData.data[1].toFixed()).toBe('21');
  });

  it('should offset outstanding principal against the wallet and keep debt when the cash is spent', () => {
    const history = HistoricalNetValue.parse({
      ...base,
      debts: [{ USDC: '100' }, {}, { USDC: '60' }, { USDC: '0' }, { USDC: '25' }],
      times: [DAY, 2 * DAY, 3 * DAY, 4 * DAY, 5 * DAY],
      values: [{ USDC: '100' }, { USDC: '0' }, {}, {}, { USDC: '25' }],
    });
    const daily = createDailyValuation(history, 'USD', 5 * DAY);
    expect(daily.update({}).missing.get('USDC')).toEqual([2 * DAY, 3 * DAY]);
    const { chartData, missing } = daily.update({
      USDC: [2, 3].map(day => ({ price: bigNumberify(day), time: day * DAY })),
    });
    expect(chartData.data.map(value => value.toFixed())).toEqual(['0', '-200', '-180', '0', '0']);
    expect(missing.size).toBe(0);
  });

  it('should reject a debt series that cannot be aligned with the balances', () => {
    expect(HistoricalNetValue.safeParse({ ...base, debts: [], times: [DAY], values: [{}] }).success).toBe(false);
  });

  it('should keep a zero opening balance and distinguish it from a history with no events', () => {
    const empty = createDailyValuation(HistoricalNetValue.parse(base), 'USD', DAY).update({});
    expect(empty.chartData.times).toEqual([]);

    const closed = createDailyValuation(HistoricalNetValue.parse({ ...base, times: [DAY], values: [{}] }), 'USD', DAY).update({});
    expect(closed.chartData.times).toEqual([DAY]);
    expect(closed.chartData.missingValues).toEqual([false]);
    expect(closed.chartData.data[0].isZero()).toBe(true);
  });
});
