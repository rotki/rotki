import type { PnlBreakdownRow } from '@/modules/history/pnl/types';
import { type BigNumber, Zero } from '@rotki/common';
import { UTC_MONTH_SHORT } from '@/modules/history/pnl/pnl-period';

const YEAR_AGGREGATION_THRESHOLD = 24;
const MIN_NON_ZERO_BAR_PERCENT = 4;
const MONTH_KEY_YEAR_PATTERN = /^(\d{4})-/;

type ChartBucket = Pick<PnlBreakdownRow, 'key' | 'numEvents' | 'realizedPnl' | 'taxfreePnl' | 'totalPnl'>;

export interface PnlChartBar {
  heightPercent: number;
  isPositive: boolean;
  key: string;
  label: string;
  numEvents: number;
  realizedPnl: BigNumber;
  shortLabel: string;
  taxfreePnl: BigNumber;
  totalPnl: BigNumber;
}

export interface PnlChartData {
  bars: PnlChartBar[];
  groupedByYear: boolean;
}

export interface TaxableSplit {
  taxablePercent: number;
  taxfreePercent: number;
}

function aggregateByYear(rows: readonly PnlBreakdownRow[]): ChartBucket[] {
  const byYear = new Map<string, ChartBucket>();

  for (const row of rows) {
    const yearMatch = MONTH_KEY_YEAR_PATTERN.exec(row.key);
    const year = yearMatch ? yearMatch[1] : row.key;
    const existing = byYear.get(year);
    if (existing) {
      existing.numEvents += row.numEvents;
      existing.realizedPnl = existing.realizedPnl.plus(row.realizedPnl);
      existing.taxfreePnl = existing.taxfreePnl.plus(row.taxfreePnl);
      existing.totalPnl = existing.totalPnl.plus(row.totalPnl);
    }
    else {
      byYear.set(year, {
        key: year,
        numEvents: row.numEvents,
        realizedPnl: row.realizedPnl,
        taxfreePnl: row.taxfreePnl,
        totalPnl: row.totalPnl,
      });
    }
  }

  return [...byYear.values()].sort((a, b) => a.key.localeCompare(b.key));
}

/**
 * Prepares zero-baseline bar data for the PnL insights chart.
 *
 * @remarks
 * Switches automatically from monthly to yearly buckets when the series spans more than 24 months
 * (e.g. multi-year All Time views) so bars remain readable.
 */
export function buildPnlChartBars(byMonth: readonly PnlBreakdownRow[]): PnlChartData {
  const groupedByYear = byMonth.length > YEAR_AGGREGATION_THRESHOLD;
  const buckets = groupedByYear ? aggregateByYear(byMonth) : byMonth;

  const yearsSpanned = groupedByYear
    ? 0
    : new Set(byMonth.map(row => MONTH_KEY_YEAR_PATTERN.exec(row.key)?.[1]).filter(Boolean)).size;

  let maxAbs: BigNumber = Zero;
  for (const bucket of buckets) {
    const abs = bucket.totalPnl.abs();
    if (abs.isGreaterThan(maxAbs))
      maxAbs = abs;
  }

  const bars: PnlChartBar[] = buckets.map((bucket) => {
    const isZero = bucket.totalPnl.isZero();
    const rawPercent = maxAbs.isZero() || isZero
      ? 0
      : bucket.totalPnl.abs().dividedBy(maxAbs).multipliedBy(100).toNumber();
    const heightPercent = isZero ? 0 : Math.min(100, Math.max(MIN_NON_ZERO_BAR_PERCENT, Math.round(rawPercent)));

    let label = bucket.key;
    let shortLabel = bucket.key;
    if (!groupedByYear) {
      const [yearStr, monthStr] = bucket.key.split('-');
      const monthIndex = Number.parseInt(monthStr ?? '', 10) - 1;
      const monthName = UTC_MONTH_SHORT[monthIndex];
      if (monthName && yearStr) {
        label = `${monthName} ${yearStr}`;
        shortLabel = yearsSpanned > 1 ? `${monthName} '${yearStr.slice(-2)}` : monthName;
      }
    }

    return {
      heightPercent,
      isPositive: !bucket.totalPnl.isNegative(),
      key: bucket.key,
      label,
      numEvents: bucket.numEvents,
      realizedPnl: bucket.realizedPnl,
      shortLabel,
      taxfreePnl: bucket.taxfreePnl,
      totalPnl: bucket.totalPnl,
    };
  });

  return { bars, groupedByYear };
}

/**
 * Percentage split between `|taxablePnl|` and `|taxfreePnl|`, or `null` when tax-free PnL is zero
 * or the two figures have opposite signs.
 */
export function computeTaxableSplit(taxablePnl: BigNumber, taxfreePnl: BigNumber): TaxableSplit | null {
  if (taxfreePnl.isZero())
    return null;
  if (!taxablePnl.isZero() && taxablePnl.isNegative() !== taxfreePnl.isNegative())
    return null;

  const absTaxable = taxablePnl.abs();
  const total = absTaxable.plus(taxfreePnl.abs());
  const taxablePercent = Math.round(absTaxable.dividedBy(total).multipliedBy(100).toNumber());
  return {
    taxablePercent,
    taxfreePercent: 100 - taxablePercent,
  };
}
