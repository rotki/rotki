import type { PnlBreakdownRow } from '@/modules/history/pnl/types';
import { type BigNumber, Zero } from '@rotki/common';
import { displayAmountFormatter } from '@/modules/assets/amount-display/amount-formatter';
import { formatUtcMonth } from '@/modules/history/pnl/pnl-period';

const YEAR_AGGREGATION_THRESHOLD = 24;
const MIN_NON_ZERO_BAR_PERCENT = 4;
const MONTH_KEY_PATTERN = /^(\d{4})-(\d{2})$/;
const MONTH_KEY_YEAR_PATTERN = /^(\d{4})-/;
const YEAR_KEY_PATTERN = /^\d{4}$/;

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
  maxPositive: BigNumber;
  minNegative: BigNumber;
  positiveSharePercent: number;
}

export interface TaxableSplit {
  taxablePercent: number;
  taxfreePercent: number;
}

export interface FiatTextFormatOptions {
  abbreviate: boolean;
  currencyLocation: 'after' | 'before';
  currencySymbol: string;
  decimalSeparator: string;
  includePlus?: boolean;
  precision: number;
  roundingMode?: BigNumber.RoundingMode;
  thousandSeparator: string;
}

function createZeroBucket(key: string): ChartBucket {
  return {
    key,
    numEvents: 0,
    realizedPnl: Zero,
    taxfreePnl: Zero,
    totalPnl: Zero,
  };
}

function parseMonthKey(key: string): { month: number; year: number } | null {
  const match = MONTH_KEY_PATTERN.exec(key);
  if (!match)
    return null;

  const year = Number.parseInt(match[1], 10);
  const month = Number.parseInt(match[2], 10);
  if (month < 1 || month > 12)
    return null;

  return { month, year };
}

function toMonthIndex(year: number, month: number): number {
  return year * 12 + (month - 1);
}

function formatMonthIndexKey(index: number): string {
  const year = Math.floor(index / 12);
  const month = (index % 12) + 1;
  return `${year}-${String(month).padStart(2, '0')}`;
}

function upsertBucket(targetMap: Map<string, ChartBucket>, key: string, row: PnlBreakdownRow): void {
  const existing = targetMap.get(key);
  if (existing) {
    existing.numEvents += row.numEvents;
    existing.realizedPnl = existing.realizedPnl.plus(row.realizedPnl);
    existing.taxfreePnl = existing.taxfreePnl.plus(row.taxfreePnl);
    existing.totalPnl = existing.totalPnl.plus(row.totalPnl);
    return;
  }

  targetMap.set(key, {
    key,
    numEvents: row.numEvents,
    realizedPnl: row.realizedPnl,
    taxfreePnl: row.taxfreePnl,
    totalPnl: row.totalPnl,
  });
}

function getMonthIndexBounds(rows: readonly PnlBreakdownRow[]): { maxIndex: number; minIndex: number } | null {
  let minIndex = Number.POSITIVE_INFINITY;
  let maxIndex = Number.NEGATIVE_INFINITY;

  for (const row of rows) {
    const parsed = parseMonthKey(row.key);
    if (!parsed)
      continue;
    const index = toMonthIndex(parsed.year, parsed.month);
    minIndex = Math.min(minIndex, index);
    maxIndex = Math.max(maxIndex, index);
  }

  return Number.isFinite(minIndex) ? { maxIndex, minIndex } : null;
}

function fillMissingMonths(
  rows: readonly PnlBreakdownRow[],
  bounds: { maxIndex: number; minIndex: number } | null,
): ChartBucket[] {
  const byKey = new Map<string, ChartBucket>();
  const fallback: ChartBucket[] = [];

  for (const row of rows) {
    if (parseMonthKey(row.key)) {
      upsertBucket(byKey, row.key, row);
    }
    else {
      fallback.push({
        key: row.key,
        numEvents: row.numEvents,
        realizedPnl: row.realizedPnl,
        taxfreePnl: row.taxfreePnl,
        totalPnl: row.totalPnl,
      });
    }
  }

  if (!bounds)
    return fallback;

  const filled: ChartBucket[] = [];
  for (let idx = bounds.minIndex; idx <= bounds.maxIndex; idx++) {
    const key = formatMonthIndexKey(idx);
    filled.push(byKey.get(key) ?? createZeroBucket(key));
  }

  return [...filled, ...fallback];
}

function aggregateByYear(rows: readonly PnlBreakdownRow[]): ChartBucket[] {
  const byYear = new Map<string, ChartBucket>();
  let minYear = Number.POSITIVE_INFINITY;
  let maxYear = Number.NEGATIVE_INFINITY;

  for (const row of rows) {
    const yearMatch = MONTH_KEY_YEAR_PATTERN.exec(row.key);
    const yearKey = yearMatch ? yearMatch[1] : row.key;
    if (YEAR_KEY_PATTERN.test(yearKey)) {
      const yearNum = Number.parseInt(yearKey, 10);
      minYear = Math.min(minYear, yearNum);
      maxYear = Math.max(maxYear, yearNum);
    }
    upsertBucket(byYear, yearKey, row);
  }

  const filledYears: ChartBucket[] = [];
  for (let year = minYear; year <= maxYear; year++) {
    const key = String(year);
    filledYears.push(byYear.get(key) ?? createZeroBucket(key));
  }

  const fallback = [...byYear.values()]
    .filter(bucket => !YEAR_KEY_PATTERN.test(bucket.key))
    .sort((a, b) => a.key.localeCompare(b.key));

  return [...filledYears, ...fallback];
}

interface VerticalRange {
  maxNegativeAbs: BigNumber;
  maxPositive: BigNumber;
  minNegative: BigNumber;
  positiveSharePercent: number;
}

function computeVerticalRange(buckets: readonly ChartBucket[]): VerticalRange {
  let maxPositive: BigNumber = Zero;
  let minNegative: BigNumber = Zero;

  for (const bucket of buckets) {
    if (bucket.totalPnl.isGreaterThan(maxPositive))
      maxPositive = bucket.totalPnl;
    else if (bucket.totalPnl.isLessThan(minNegative))
      minNegative = bucket.totalPnl;
  }

  const maxNegativeAbs = minNegative.abs();
  const hasPositive = maxPositive.isGreaterThan(0);
  const hasNegative = maxNegativeAbs.isGreaterThan(0);

  let positiveSharePercent = 50;
  if (hasPositive && !hasNegative) {
    positiveSharePercent = 100;
  }
  else if (!hasPositive && hasNegative) {
    positiveSharePercent = 0;
  }
  else if (hasPositive && hasNegative) {
    const totalRange = maxPositive.plus(maxNegativeAbs);
    const rawShare = maxPositive.dividedBy(totalRange).multipliedBy(100).toNumber();
    const clamped = Math.min(100 - MIN_NON_ZERO_BAR_PERCENT, Math.max(MIN_NON_ZERO_BAR_PERCENT, rawShare));
    positiveSharePercent = Math.round(clamped * 100) / 100;
  }

  return { maxNegativeAbs, maxPositive, minNegative, positiveSharePercent };
}

function formatBarLabels(
  key: string,
  groupedByYear: boolean,
  yearsSpanned: number,
  locale?: string,
): { label: string; shortLabel: string } {
  if (groupedByYear)
    return { label: key, shortLabel: key };

  const parsed = parseMonthKey(key);
  if (!parsed)
    return { label: key, shortLabel: key };

  const utcDate = new Date(Date.UTC(parsed.year, parsed.month - 1, 1));
  return {
    label: formatUtcMonth(utcDate, { locale, month: 'short', year: 'numeric' }),
    shortLabel: yearsSpanned > 1
      ? formatUtcMonth(utcDate, { locale, month: 'short', year: '2-digit' })
      : formatUtcMonth(utcDate, { locale, month: 'short' }),
  };
}

function computeBarHeightPercent(totalPnl: BigNumber, sideMax: BigNumber): number {
  if (totalPnl.isZero() || sideMax.isZero())
    return 0;

  const rawPercent = totalPnl.abs().dividedBy(sideMax).multipliedBy(100).toNumber();
  return Math.min(100, Math.max(MIN_NON_ZERO_BAR_PERCENT, Math.round(rawPercent)));
}

/**
 * Prepares proportional zero-baseline bar data for the PnL insights chart.
 *
 * @remarks
 * Fills gaps between the first and last month (or year) with zero buckets so time spacing stays
 * continuous, switches to yearly buckets when the span exceeds 24 months, and allocates vertical
 * plot height proportionally to the positive and negative ranges.
 */
export function buildPnlChartBars(byMonth: readonly PnlBreakdownRow[], locale?: string): PnlChartData {
  const bounds = getMonthIndexBounds(byMonth);
  const monthSpan = bounds ? bounds.maxIndex - bounds.minIndex + 1 : 0;
  const groupedByYear = monthSpan > YEAR_AGGREGATION_THRESHOLD || byMonth.length > YEAR_AGGREGATION_THRESHOLD;
  const buckets = groupedByYear ? aggregateByYear(byMonth) : fillMissingMonths(byMonth, bounds);

  const yearsSpanned = groupedByYear
    ? 0
    : new Set(buckets.map(row => MONTH_KEY_YEAR_PATTERN.exec(row.key)?.[1]).filter(Boolean)).size;

  const { maxNegativeAbs, maxPositive, minNegative, positiveSharePercent } = computeVerticalRange(buckets);

  const bars: PnlChartBar[] = buckets.map((bucket) => {
    const isPositive = !bucket.totalPnl.isNegative();
    const { label, shortLabel } = formatBarLabels(bucket.key, groupedByYear, yearsSpanned, locale);

    return {
      heightPercent: computeBarHeightPercent(bucket.totalPnl, isPositive ? maxPositive : maxNegativeAbs),
      isPositive,
      key: bucket.key,
      label,
      numEvents: bucket.numEvents,
      realizedPnl: bucket.realizedPnl,
      shortLabel,
      taxfreePnl: bucket.taxfreePnl,
      totalPnl: bucket.totalPnl,
    };
  });

  return { bars, groupedByYear, maxPositive, minNegative, positiveSharePercent };
}

/**
 * Formats a fiat value as plain text using the same `displayAmountFormatter` rules, rounding mode,
 * and currency symbol placement as `FiatDisplay`.
 */
export function formatFiatText(value: BigNumber, options: FiatTextFormatOptions): string {
  if (value.isNaN())
    return '-';

  const formatted = displayAmountFormatter.format(
    value,
    options.precision,
    options.thousandSeparator,
    options.decimalSeparator,
    options.roundingMode,
    options.abbreviate,
  );
  const signed = options.includePlus && value.isGreaterThan(0) ? `+${formatted}` : formatted;
  if (!options.currencySymbol)
    return signed;

  return options.currencyLocation === 'before'
    ? `${options.currencySymbol} ${signed}`
    : `${signed} ${options.currencySymbol}`;
}

/**
 * Percentage split between taxable and tax-free gains, or `null` when tax-free PnL is not
 * positive or taxable PnL is negative (losses are never shown as a tax-free gain split).
 */
export function computeTaxableSplit(taxablePnl: BigNumber, taxfreePnl: BigNumber): TaxableSplit | null {
  if (!taxfreePnl.isGreaterThan(0) || !taxablePnl.isGreaterThanOrEqualTo(0))
    return null;

  const total = taxablePnl.plus(taxfreePnl);
  const taxablePercent = Math.round(taxablePnl.dividedBy(total).multipliedBy(100).toNumber());
  return {
    taxablePercent,
    taxfreePercent: 100 - taxablePercent,
  };
}

/** The narrowest bar (`min-w-4`) plus the `gap-1.5` after it: below this the chart scrolls. */
export const MIN_BAR_SLOT_PX = 22;

/** Room a short month label such as `Nov 24` needs before neighboring labels collide. */
const MIN_LABEL_SLOT_PX = 48;

/**
 * How often to show a bar label (every n-th bar) so each shown label has room, instead of
 * truncating all of them when a long continuous range leaves each bar a narrow slot.
 */
export function chartLabelStep(barCount: number, plotWidth: number): number {
  if (barCount === 0 || plotWidth <= 0)
    return 1;
  const slotWidth = Math.max(plotWidth, barCount * MIN_BAR_SLOT_PX) / barCount;
  return Math.max(1, Math.ceil(MIN_LABEL_SLOT_PX / slotWidth));
}
