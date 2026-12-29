import type { LocationQuery, LocationQueryRaw } from 'vue-router';
import type { PnlSummaryFilter } from '@/modules/history/pnl/types';
import { Quarter } from '@/modules/settings/types/frontend-settings';

export const ALL_TIME_YEAR = 'all-time';

export const CUSTOM_YEAR = 'custom';

export const CustomRangeError = {
  INVERTED: 'inverted',
  START_IN_FUTURE: 'start_in_future',
} as const;

export type CustomRangeError = typeof CustomRangeError[keyof typeof CustomRangeError];

const MIN_PNL_YEAR = 2009;
const RECENT_YEAR_COUNT = 4;
const PNL_PERIOD_QUERY_KEYS = ['year', 'quarter', 'from', 'to'] as const;
const MANAGED_QUERY_KEYS: ReadonlySet<string> = new Set(PNL_PERIOD_QUERY_KEYS);
const VALID_QUARTERS: ReadonlySet<string> = new Set<string>(Object.values(Quarter));

const QUARTER_MONTH_BOUNDS: Record<Quarter, { endMonth: number; startMonth: number }> = {
  [Quarter.ALL]: { endMonth: 11, startMonth: 0 },
  [Quarter.Q1]: { endMonth: 2, startMonth: 0 },
  [Quarter.Q2]: { endMonth: 5, startMonth: 3 },
  [Quarter.Q3]: { endMonth: 8, startMonth: 6 },
  [Quarter.Q4]: { endMonth: 11, startMonth: 9 },
};

const APP_LOCALE_TO_BCP47: Readonly<Record<string, string>> = {
  cn: 'zh',
  gr: 'el',
};

const UTC_FORMATTER_CACHE = new Map<string, Intl.DateTimeFormat>();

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

export interface UtcMonthFormatOptions {
  locale?: string;
  month?: 'long' | 'short';
  year?: '2-digit' | 'numeric';
}

function normalizeIntlLocale(locale?: string): string {
  const trimmed = locale?.trim();
  if (!trimmed)
    return 'en';
  return APP_LOCALE_TO_BCP47[trimmed.toLowerCase()] ?? trimmed;
}

function getUtcFormatter(
  locale: string | undefined,
  cacheKey: string,
  options: Intl.DateTimeFormatOptions,
): Intl.DateTimeFormat {
  const tag = normalizeIntlLocale(locale);
  const fullKey = `${tag}|${cacheKey}`;
  const cached = UTC_FORMATTER_CACHE.get(fullKey);
  if (cached)
    return cached;

  let formatter: Intl.DateTimeFormat;
  try {
    formatter = new Intl.DateTimeFormat(tag, { ...options, timeZone: 'UTC' });
  }
  catch {
    formatter = new Intl.DateTimeFormat('en', { ...options, timeZone: 'UTC' });
  }
  UTC_FORMATTER_CACHE.set(fullKey, formatter);
  return formatter;
}

/**
 * Formats a UTC calendar date with an abbreviated month (e.g. `Jan 1, 2025` in `en`),
 * falling back to `'en'` when `locale` is omitted, empty, or unrecognized.
 */
export function formatUtcDate(date: Date, locale?: string): string {
  return getUtcFormatter(locale, 'date', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  }).format(date);
}

/**
 * Formats a UTC month label (optionally including year) using the active locale,
 * falling back to `'en'` when `locale` is omitted, empty, or unrecognized.
 */
export function formatUtcMonth(date: Date, options: UtcMonthFormatOptions = {}): string {
  const month = options.month ?? 'short';
  const year = options.year;
  return getUtcFormatter(options.locale, `month:${month}:${year ?? ''}`, {
    month,
    ...(year ? { year } : {}),
  }).format(date);
}

function formatUtcBound(unixSeconds: number, boundary: 'start' | 'end', locale?: string): string {
  const date = new Date(unixSeconds * 1000);
  const datePart = formatUtcDate(date, locale);
  const hh = date.getUTCHours();
  const mm = date.getUTCMinutes();
  const ss = date.getUTCSeconds();
  const isDayBoundary = boundary === 'start'
    ? hh === 0 && mm === 0 && ss === 0
    : hh === 23 && mm === 59 && ss === 59;
  if (isDayBoundary)
    return datePart;

  const hhmm = `${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}`;
  return ss === 0 ? `${datePart} ${hhmm}` : `${datePart} ${hhmm}:${String(ss).padStart(2, '0')}`;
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
  return Number.isFinite(new Date(parsed * 1000).getTime()) ? parsed : undefined;
}

function isQuarterValue(value: string): value is Quarter {
  return VALID_QUARTERS.has(value);
}

function defaultPeriodState(year: string): PnlPeriodState {
  return { customEnd: undefined, customStart: undefined, quarter: Quarter.ALL, year };
}

export function getRecentYears(now: Date = new Date()): string[] {
  const currentYear = now.getUTCFullYear();
  return Array.from({ length: RECENT_YEAR_COUNT }, (_, i) => String(currentYear - i));
}

export function getOlderYears(now: Date = new Date()): string[] {
  const start = now.getUTCFullYear() - RECENT_YEAR_COUNT;
  const length = Math.max(0, start - MIN_PNL_YEAR + 1);
  return Array.from({ length }, (_, i) => String(start - i));
}

/** Exact inclusive UTC bounds in Unix seconds for the given calendar year and quarter. */
export function getQuarterUtcBounds(year: number, quarter: Quarter): UtcPeriodBounds {
  const { endMonth, startMonth } = QUARTER_MONTH_BOUNDS[quarter];
  return {
    fromTimestamp: Math.floor(Date.UTC(year, startMonth, 1, 0, 0, 0) / 1000),
    toTimestamp: Math.floor(Date.UTC(year, endMonth + 1, 0, 23, 59, 59) / 1000),
  };
}

/** True when the start of the given year+quarter lies strictly after `nowSeconds`. */
export function isQuarterInFuture(
  year: string,
  quarter: Quarter,
  nowSeconds: number = Math.floor(Date.now() / 1000),
): boolean {
  if (year === ALL_TIME_YEAR || year === CUSTOM_YEAR)
    return false;

  const numericYear = Number.parseInt(year, 10);
  return Number.isFinite(numericYear) && getQuarterUtcBounds(numericYear, quarter).fromTimestamp > nowSeconds;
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
  return typeof unprocessedFromTs === 'number'
    && Number.isFinite(unprocessedFromTs)
    && unprocessedFromTs > 0
    && toTimestamp !== undefined
    && unprocessedFromTs >= (toTimestamp + 1) * 1000;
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
  return Number.isFinite(numericYear) ? getQuarterUtcBounds(numericYear, quarter) : {};
}

/**
 * Formats a UTC range label such as `Jan 1, 2025 – Dec 31, 2025 · UTC`, or returns `null` when
 * neither bound is set (all time).
 *
 * @remarks
 * Non-day-boundary custom timestamps include UTC time (`HH:MM` or `HH:MM:SS`) so local-time
 * custom picker selections remain unambiguous against the UTC label.
 */
export function formatUtcRangeLabel(
  fromTimestamp?: number,
  toTimestamp?: number,
  locale?: string,
): string | null {
  if (fromTimestamp === undefined && toTimestamp === undefined)
    return null;

  const startLabel = fromTimestamp !== undefined ? formatUtcBound(fromTimestamp, 'start', locale) : '…';
  const endLabel = toTimestamp !== undefined ? formatUtcBound(toTimestamp, 'end', locale) : '…';
  return `${startLabel} – ${endLabel} · UTC`;
}

function resolveQueryQuarter(rawYear: string, rawQuarter: string | undefined, nowSeconds: number): Quarter {
  if (!rawQuarter || !isQuarterValue(rawQuarter) || isQuarterInFuture(rawYear, rawQuarter, nowSeconds))
    return Quarter.ALL;
  return rawQuarter;
}

/** Restores a persisted PnL period from URL query parameters, falling back to `defaultYear`. */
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

  const numericYear = /^\d{4}$/.test(rawYear) ? Number.parseInt(rawYear, 10) : Number.NaN;
  const maxYear = new Date(nowSeconds * 1000).getUTCFullYear();
  if (!(numericYear >= MIN_PNL_YEAR && numericYear <= maxYear))
    return defaultPeriodState(defaultYear);

  return {
    customEnd: undefined,
    customStart: undefined,
    quarter: resolveQueryQuarter(rawYear, firstQueryString(query.quarter), nowSeconds),
    year: rawYear,
  };
}

/** Serializes the active PnL period into URL query fields (`year`, plus `quarter` or `from`/`to`). */
export function serializePeriodQuery(state: PnlPeriodState): Record<string, string> {
  const params: Record<string, string> = { year: state.year };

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

/** Merges serialized PnL period fields into an existing query object while preserving unrelated keys. */
export function mergePeriodQuery(
  currentQuery: LocationQuery,
  state: PnlPeriodState,
): { changed: boolean; query: LocationQueryRaw } {
  const nextPeriod = serializePeriodQuery(state);
  const changed = PNL_PERIOD_QUERY_KEYS.some(key => firstQueryString(currentQuery[key]) !== nextPeriod[key]);

  const preserved: LocationQueryRaw = {};
  for (const [key, value] of Object.entries(currentQuery)) {
    if (!MANAGED_QUERY_KEYS.has(key))
      preserved[key] = value;
  }

  return { changed, query: { ...preserved, ...nextPeriod } };
}

function formatUtcCompactDate(unixSeconds: number): string {
  return new Date(unixSeconds * 1000).toISOString().slice(0, 10).replaceAll('-', '');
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
