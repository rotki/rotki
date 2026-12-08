import type { LocationQuery, LocationQueryRaw } from 'vue-router';
import type { PnlSummaryFilter } from '@/modules/history/pnl/types';
import { Quarter } from '@/modules/settings/types/frontend-settings';

export const UTC_MONTH_SHORT = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'] as const;

export const ALL_TIME_YEAR = 'all-time';

export const CUSTOM_YEAR = 'custom';

export const CustomRangeError = {
  INVERTED: 'inverted',
  START_IN_FUTURE: 'start_in_future',
} as const;

export type CustomRangeError = typeof CustomRangeError[keyof typeof CustomRangeError];

const MIN_PNL_YEAR = 2009;

const RECENT_YEAR_COUNT = 5;

const PNL_PERIOD_QUERY_KEYS = ['year', 'quarter', 'from', 'to'] as const;

const VALID_QUARTERS: ReadonlySet<string> = new Set<string>(Object.values(Quarter));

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

export interface PnlPeriodState {
  customEnd: number | undefined;
  customStart: number | undefined;
  quarter: Quarter;
  year: string;
}

function pad2(value: number): string {
  return String(value).padStart(2, '0');
}

function isUtcDayBoundary(date: Date, boundary: 'start' | 'end'): boolean {
  if (boundary === 'start')
    return date.getUTCHours() === 0 && date.getUTCMinutes() === 0 && date.getUTCSeconds() === 0;
  return date.getUTCHours() === 23 && date.getUTCMinutes() === 59 && date.getUTCSeconds() === 59;
}

function formatUtcBound(unixSeconds: number, boundary: 'start' | 'end'): string {
  const date = new Date(unixSeconds * 1000);
  const datePart = `${UTC_MONTH_SHORT[date.getUTCMonth()]} ${date.getUTCDate()}, ${date.getUTCFullYear()}`;
  if (isUtcDayBoundary(date, boundary))
    return datePart;

  const hh = pad2(date.getUTCHours());
  const mm = pad2(date.getUTCMinutes());
  const ss = date.getUTCSeconds();
  const timePart = ss === 0 ? `${hh}:${mm}` : `${hh}:${mm}:${pad2(ss)}`;
  return `${datePart} ${timePart}`;
}

function firstQueryString(raw: unknown): string | undefined {
  if (typeof raw === 'string')
    return raw;
  if (Array.isArray(raw) && typeof raw[0] === 'string')
    return raw[0];
  return undefined;
}

function parseUnixSecondsParam(raw: unknown): number | undefined {
  const text = firstQueryString(raw);
  if (text === undefined || !/^\d+$/.test(text))
    return undefined;
  const parsed = Number.parseInt(text, 10);
  return Number.isSafeInteger(parsed) ? parsed : undefined;
}

function isQuarterValue(value: string): value is Quarter {
  return VALID_QUARTERS.has(value);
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

/**
 * True when all unprocessed history lies strictly after the selected period's end bound,
 * meaning the period itself is unaffected by pending processing.
 *
 * @param unprocessedFromTs - Earliest unprocessed event timestamp in milliseconds (`0`, `null`, or `undefined` when unavailable).
 * @param toTimestamp - Inclusive period end bound in Unix seconds (`undefined` for open-ended ranges).
 */
export function isStaleAfterPeriod(
  unprocessedFromTs: number | null | undefined,
  toTimestamp?: number,
): boolean {
  return unprocessedFromTs !== null
    && unprocessedFromTs !== undefined
    && Number.isFinite(unprocessedFromTs)
    && unprocessedFromTs > 0
    && toTimestamp !== undefined
    && toTimestamp * 1000 < unprocessedFromTs;
}

/**
 * Validates custom period bounds against both the `/history/events/` period pill (`start < end`)
 * and the backend `TimestampRangeSchema` default (`to_timestamp = ts_now` when omitted).
 */
export function getCustomRangeError(
  year: string,
  customStart?: number,
  customEnd?: number,
  nowSeconds: number = Math.floor(Date.now() / 1000),
): CustomRangeError | null {
  if (year !== CUSTOM_YEAR)
    return null;
  if (customStart !== undefined && customEnd !== undefined && customStart >= customEnd)
    return CustomRangeError.INVERTED;
  if (customStart !== undefined && customEnd === undefined && customStart > nowSeconds)
    return CustomRangeError.START_IN_FUTURE;
  return null;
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
 *
 * @remarks
 * Non-day-boundary custom timestamps include UTC time (`HH:MM` or `HH:MM:SS`) so local-time
 * custom picker selections remain unambiguous against the UTC label.
 */
export function formatUtcRangeLabel(fromTimestamp?: number, toTimestamp?: number): string | null {
  if (fromTimestamp === undefined && toTimestamp === undefined)
    return null;

  const startLabel = fromTimestamp !== undefined ? formatUtcBound(fromTimestamp, 'start') : '…';
  const endLabel = toTimestamp !== undefined ? formatUtcBound(toTimestamp, 'end') : '…';
  return `${startLabel} – ${endLabel} · UTC`;
}

function defaultPeriodState(year: string): PnlPeriodState {
  return {
    customEnd: undefined,
    customStart: undefined,
    quarter: Quarter.ALL,
    year,
  };
}

function parseCalendarYearQuery(
  rawYear: string,
  rawQuarter: string | undefined,
  nowSeconds: number,
): PnlPeriodState | null {
  if (!/^\d{4}$/.test(rawYear))
    return null;

  const numericYear = Number.parseInt(rawYear, 10);
  const maxYear = new Date(nowSeconds * 1000).getUTCFullYear();
  if (numericYear < MIN_PNL_YEAR || numericYear > maxYear)
    return null;

  const quarter = rawQuarter && isQuarterValue(rawQuarter) && !isQuarterInFuture(rawYear, rawQuarter, nowSeconds)
    ? rawQuarter
    : Quarter.ALL;
  return {
    customEnd: undefined,
    customStart: undefined,
    quarter,
    year: rawYear,
  };
}

/**
 * Restores a persisted PnL period from URL query parameters, falling back to `defaultYear`.
 */
export function parsePeriodQuery(
  query: Record<string, unknown>,
  defaultYear: string,
  nowSeconds: number = Math.floor(Date.now() / 1000),
): PnlPeriodState {
  const rawYear = firstQueryString(query.year);
  if (!rawYear)
    return defaultPeriodState(defaultYear);

  if (rawYear === ALL_TIME_YEAR)
    return defaultPeriodState(ALL_TIME_YEAR);

  if (rawYear === CUSTOM_YEAR) {
    return {
      customEnd: parseUnixSecondsParam(query.to),
      customStart: parseUnixSecondsParam(query.from),
      quarter: Quarter.ALL,
      year: CUSTOM_YEAR,
    };
  }

  return parseCalendarYearQuery(rawYear, firstQueryString(query.quarter), nowSeconds)
    ?? defaultPeriodState(defaultYear);
}

/**
 * Serializes the active PnL period into URL query fields (`year`, plus `quarter` or `from`/`to`).
 */
export function serializePeriodQuery(state: PnlPeriodState): Record<string, string> {
  const params: Record<string, string> = {
    year: state.year,
  };

  if (state.year === CUSTOM_YEAR) {
    if (state.customStart !== undefined)
      params.from = String(state.customStart);
    if (state.customEnd !== undefined)
      params.to = String(state.customEnd);
  }
  else if (state.year !== ALL_TIME_YEAR && state.quarter !== Quarter.ALL) {
    params.quarter = state.quarter;
  }

  return params;
}

/**
 * Merges serialized PnL period fields into an existing query object while preserving unrelated keys.
 */
export function mergePeriodQuery(
  currentQuery: LocationQuery,
  state: PnlPeriodState,
): { changed: boolean; query: LocationQueryRaw } {
  const nextPeriod = serializePeriodQuery(state);
  let changed = false;
  for (const key of PNL_PERIOD_QUERY_KEYS) {
    if (firstQueryString(currentQuery[key]) !== nextPeriod[key]) {
      changed = true;
      break;
    }
  }

  const merged: LocationQueryRaw = {};
  const managedKeys: ReadonlySet<string> = new Set(PNL_PERIOD_QUERY_KEYS);
  for (const [key, value] of Object.entries(currentQuery)) {
    if (!managedKeys.has(key))
      merged[key] = value;
  }

  return {
    changed,
    query: { ...merged, ...nextPeriod },
  };
}
