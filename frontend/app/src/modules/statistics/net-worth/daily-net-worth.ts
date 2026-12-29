import type { NetValueChartData } from '@/modules/dashboard/graph/types';
import type { HistoricalNetValue } from '@/modules/statistics/net-worth/historical-net-value';
import type { KnownPrice } from '@/modules/statistics/pricing/price-series';
import { type BigNumber, One, Zero } from '@rotki/common';
import { SECONDS_PER_DAY } from '@/modules/core/common/constraints';

type PriceSeries = Readonly<Record<string, readonly KnownPrice[]>>;

interface BalanceChange {
  readonly index: number;
  readonly amount: BigNumber;
}

export interface DailyNetWorth {
  readonly chartData: NetValueChartData;
  readonly missing: ReadonlyMap<string, readonly number[]>;
}

interface DailyValuation {
  update: (prices: PriceSeries) => DailyNetWorth;
}

function dailyQuotes(points: readonly KnownPrice[] = []): Map<number, BigNumber> {
  return new Map(points.map(({ price, time }) => [time, price]));
}

/** A wallet and the loan it funds can change independently. Carry both until explicitly closed. */
function changesByAsset({ debts = [], liabilityAssets, times, values }: HistoricalNetValue): Map<string, BalanceChange[]> {
  const liabilities = new Set(liabilityAssets);
  const changes = new Map<string, BalanceChange[]>();
  const holdings = new Map<string, BigNumber>();
  const loans = new Map<string, BigNumber>();

  function netAmount(asset: string): BigNumber {
    const balance = holdings.get(asset) ?? Zero;
    const loan = loans.get(asset);
    return loan ? balance.minus(loan) : balance;
  }

  for (const [i, row] of values.entries()) {
    const index = (times[i] - times[0]) / SECONDS_PER_DAY;
    const debt = debts[i] ?? {};
    for (const [asset, balance] of Object.entries(row))
      holdings.set(asset, liabilities.has(asset) ? balance.negated() : balance);
    for (const [asset, balance] of Object.entries(debt))
      loans.set(asset, balance);

    for (const asset of new Set([...Object.keys(row), ...Object.keys(debt)])) {
      const history = changes.get(asset) ?? [];
      history.push({ amount: netAmount(asset), index });
      changes.set(asset, history);
    }
  }
  return changes;
}

/**
 * Maintains daily totals from sparse absolute balances. A price edit replaces only the affected
 * asset's contribution, even when other assets have years of daily prices.
 */
export function createDailyValuation(history: HistoricalNetValue, currency: string, today: number): DailyValuation {
  const changes = changesByAsset(history);
  const times: number[] = [];
  for (let day = history.times[0]; day <= today; day += SECONDS_PER_DAY)
    times.push(day);

  const data = times.map(() => Zero);
  const held = times.map(() => 0);
  const priced = times.map(() => 0);
  const missing = new Map<string, number[]>();
  let previous: PriceSeries | undefined;
  let result: DailyNetWorth | undefined;

  function applyPrice(index: number, amount: BigNumber, oldPrice?: BigNumber, price?: BigNumber): void {
    if (!previous)
      held[index]++;
    if (oldPrice === price)
      return;
    priced[index] += Number(price !== undefined) - Number(oldPrice !== undefined);
    data[index] = data[index].plus(amount.multipliedBy((price ?? Zero).minus(oldPrice ?? Zero)));
  }

  function reprice(asset: string, history: BalanceChange[], points: readonly KnownPrice[]): void {
    const before = dailyQuotes(previous?.[asset]);
    const after = dailyQuotes(points);
    const gaps: number[] = [];
    for (const [i, { amount, index }] of history.entries()) {
      if (amount.isZero())
        continue;

      const end = history[i + 1]?.index ?? times.length;
      for (let j = index; j < end; j++) {
        const day = times[j];
        const price = asset === currency ? One : after.get(day);
        if (price === undefined)
          gaps.push(day);
        applyPrice(j, amount, before.get(day), price);
      }
    }
    if (gaps.length > 0)
      missing.set(asset, gaps);
    else
      missing.delete(asset);
  }

  function update(prices: PriceSeries): DailyNetWorth {
    for (const [asset, history] of changes) {
      if (previous && (asset === currency || previous[asset] === prices[asset]))
        continue;
      reprice(asset, history, prices[asset] ?? []);
      result = undefined;
    }
    previous = prices;
    result ??= {
      chartData: {
        data: [...data],
        estimated: priced.map((count, i) => count > 0 && count < held[i]),
        historical: true,
        missingValues: priced.map((count, i) => count === 0 && held[i] > 0),
        snapshotCount: 0,
        times,
      },
      missing: new Map(missing),
    };
    return result;
  }

  return { update };
}
