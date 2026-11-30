import type { PnlSummaryFilter } from '@/modules/history/pnl/types';
import { Quarter } from '@/modules/settings/types/frontend-settings';

export const UTC_MONTH_SHORT = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'] as const;

function formatUtcShortDate(unixSeconds: number): string {
  const date = new Date(unixSeconds * 1000);
  return `${UTC_MONTH_SHORT[date.getUTCMonth()]} ${date.getUTCDate()}, ${date.getUTCFullYear()}`;
}

function formatUtcCompactDate(unixSeconds: number): string {
  return new Date(unixSeconds * 1000).toISOString().slice(0, 10).replaceAll('-', '');
}

export const ALL_TIME_YEAR = 'all-time';

export const CUSTOM_YEAR = 'custom';

const MIN_PNL_YEAR = 2016;

const RECENT_YEAR_COUNT = 5;

const QUARTER_MONTH_BOUNDS: Record<Quarter, { endMonth: number; startMonth: number }> = {
  [Quarter.ALL]: { endMonth: 11, startMonth: 0 },
  [Quarter.Q1]: { endMonth: 2, startMonth: 0 },
  [Quarter.Q2]: { endMonth: 5, startMonth: 3 },
  [Quarter.Q3]: { endMonth: 8, startMonth: 6 },
  [Quarter.Q4]: { endMonth: 11, startMonth: 9 },
};

export interface UtcPeriodBounds {
  fromTimestamp: number;
  toTimestamp: number;
}

export function getRecentYears(now: Date = new Date()): string[] {
  const currentYear = now.getUTCFullYear();
  const years: string[] = [];
  for (let y = currentYear; y > currentYear - RECENT_YEAR_COUNT; y--)
    years.push(String(y));
  return years;
}

export function getOlderYears(now: Date = new Date()): string[] {
  const currentYear = now.getUTCFullYear();
  const years: string[] = [];
  for (let y = currentYear - RECENT_YEAR_COUNT; y >= MIN_PNL_YEAR; y--)
    years.push(String(y));
  return years;
}

/**
 * Exact inclusive UTC bounds in Unix seconds for the given calendar year and quarter.
 */
export function getQuarterUtcBounds(year: number, quarter: Quarter): UtcPeriodBounds {
  const { endMonth, startMonth } = QUARTER_MONTH_BOUNDS[quarter];
  const fromTimestamp = Math.floor(Date.UTC(year, startMonth, 1, 0, 0, 0) / 1000);
  const toTimestamp = Math.floor(Date.UTC(year, endMonth + 1, 0, 23, 59, 59) / 1000);
  return { fromTimestamp, toTimestamp };
}

/**
 * True when the start of the given year+quarter lies strictly after `nowSeconds`.
 */
export function isQuarterInFuture(
  year: string,
  quarter: Quarter,
  nowSeconds: number = Math.floor(Date.now() / 1000),
): boolean {
  if (year === ALL_TIME_YEAR || year === CUSTOM_YEAR)
    return false;

  const numericYear = Number.parseInt(year, 10);
  if (!Number.isFinite(numericYear))
    return false;

  return getQuarterUtcBounds(numericYear, quarter).fromTimestamp > nowSeconds;
}

export function resolvePeriodFilter(
  year: string,
  quarter: Quarter,
  customStart?: number,
  customEnd?: number,
): PnlSummaryFilter {
  if (year === ALL_TIME_YEAR)
    return {};

  if (year === CUSTOM_YEAR) {
    return {
      ...(customStart !== undefined ? { fromTimestamp: customStart } : {}),
      ...(customEnd !== undefined ? { toTimestamp: customEnd } : {}),
    };
  }

  const numericYear = Number.parseInt(year, 10);
  if (!Number.isFinite(numericYear))
    return {};

  return getQuarterUtcBounds(numericYear, quarter);
}

/**
 * Formats a UTC range label such as `Jan 1, 2025 – Dec 31, 2025 · UTC`, or returns `null` when
 * neither bound is set (all time).
 */
export function formatUtcRangeLabel(fromTimestamp?: number, toTimestamp?: number): string | null {
  if (fromTimestamp === undefined && toTimestamp === undefined)
    return null;

  const startLabel = fromTimestamp !== undefined ? formatUtcShortDate(fromTimestamp) : '…';
  const endLabel = toTimestamp !== undefined ? formatUtcShortDate(toTimestamp) : '…';
  return `${startLabel} – ${endLabel} · UTC`;
}

/**
 * Formats a period slug from UTC timestamp bounds matching backend `_format_period_slug`:
 * `all_time`, `YYYY` (exact UTC full year), `YYYYMMDD_to_YYYYMMDD`, `from_YYYYMMDD`, or `until_YYYYMMDD`.
 */
export function buildPeriodSlug({ fromTimestamp, toTimestamp }: PnlSummaryFilter): string {
  if (fromTimestamp !== undefined && toTimestamp !== undefined) {
    const year = new Date(fromTimestamp * 1000).getUTCFullYear();
    const fullYear = getQuarterUtcBounds(year, Quarter.ALL);
    if (fullYear.fromTimestamp === fromTimestamp && fullYear.toTimestamp === toTimestamp)
      return String(year);
    return `${formatUtcCompactDate(fromTimestamp)}_to_${formatUtcCompactDate(toTimestamp)}`;
  }

  if (fromTimestamp !== undefined)
    return `from_${formatUtcCompactDate(fromTimestamp)}`;
  if (toTimestamp !== undefined)
    return `until_${formatUtcCompactDate(toTimestamp)}`;
  return 'all_time';
}
