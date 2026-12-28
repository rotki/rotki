import { describe, expect, it } from 'vitest';
import {
  ALL_TIME_YEAR,
  buildPeriodSlug,
  CUSTOM_YEAR,
  CustomRangeError,
  formatUtcDate,
  formatUtcMonth,
  formatUtcRangeLabel,
  getCustomRangeError,
  getOlderYears,
  getQuarterUtcBounds,
  getRecentYears,
  isQuarterInFuture,
  isStaleAfterPeriod,
  mergePeriodQuery,
  parsePeriodQuery,
  resolvePeriodFilter,
  serializePeriodQuery,
} from '@/modules/history/pnl/pnl-period';
import { Quarter } from '@/modules/settings/types/frontend-settings';

describe('buildPeriodSlug', () => {
  it('should name full years, partial and open-ended periods like the backend does', () => {
    expect(buildPeriodSlug({})).toBe('all_time');
    expect(buildPeriodSlug(getQuarterUtcBounds(2025, Quarter.ALL))).toBe('2025');
    expect(buildPeriodSlug(getQuarterUtcBounds(2025, Quarter.Q3))).toBe('20250701_to_20250930');
    expect(buildPeriodSlug({ fromTimestamp: 1736467200 })).toBe('from_20250110');
    expect(buildPeriodSlug({ toTimestamp: 1750377600 })).toBe('until_20250620');
  });
});

describe('pnl period helpers', () => {
  it('should split recent five years and older years back to 2009 in UTC', () => {
    const now = new Date('2025-06-15T12:00:00Z');
    expect(getRecentYears(now)).toEqual(['2025', '2024', '2023', '2022']);
    expect(getOlderYears(now)).toEqual(Array.from({ length: 13 }, (_, i) => String(2021 - i)));
  });

  it('should compute exact inclusive UTC bounds for full years and leap-year Q1', () => {
    expect(getQuarterUtcBounds(2024, Quarter.Q1)).toEqual({
      fromTimestamp: Date.UTC(2024, 0, 1, 0, 0, 0) / 1000,
      toTimestamp: Date.UTC(2024, 2, 31, 23, 59, 59) / 1000,
    });
    expect(getQuarterUtcBounds(2025, Quarter.ALL)).toEqual({
      fromTimestamp: Date.UTC(2025, 0, 1, 0, 0, 0) / 1000,
      toTimestamp: Date.UTC(2025, 11, 31, 23, 59, 59) / 1000,
    });
    expect(getQuarterUtcBounds(2025, Quarter.Q2)).toEqual({
      fromTimestamp: Date.UTC(2025, 3, 1, 0, 0, 0) / 1000,
      toTimestamp: Date.UTC(2025, 5, 30, 23, 59, 59) / 1000,
    });
  });

  it('should identify future quarters relative to a UTC timestamp', () => {
    const midMay2025 = Date.UTC(2025, 4, 15, 0, 0, 0) / 1000;

    expect(isQuarterInFuture('2025', Quarter.Q1, midMay2025)).toBe(false);
    expect(isQuarterInFuture('2025', Quarter.Q2, midMay2025)).toBe(false);
    expect(isQuarterInFuture('2025', Quarter.Q3, midMay2025)).toBe(true);
    expect(isQuarterInFuture('2025', Quarter.Q4, midMay2025)).toBe(true);
    expect(isQuarterInFuture(ALL_TIME_YEAR, Quarter.Q4, midMay2025)).toBe(false);
    expect(isQuarterInFuture(CUSTOM_YEAR, Quarter.Q4, midMay2025)).toBe(false);
  });

  it('should detect when unprocessed history starts strictly after the selected period end', () => {
    const periodEndSeconds = 1735689599;
    const periodEndMs = periodEndSeconds * 1000 + 999;

    for (const invalidTs of [null, undefined, 0, -1000, Number.NaN, Number.POSITIVE_INFINITY, periodEndMs - 1, periodEndMs])
      expect(isStaleAfterPeriod(invalidTs, periodEndSeconds)).toBe(false);

    expect(isStaleAfterPeriod(periodEndMs + 1, undefined)).toBe(false);
    expect(isStaleAfterPeriod(periodEndMs + 1, periodEndSeconds)).toBe(true);
  });

  it('should validate custom ranges for inverted, equal, and open-ended future start bounds', () => {
    const now = 1750000000;

    expect(getCustomRangeError('2025', now + 100, now - 100, now)).toBeNull();
    expect(getCustomRangeError(CUSTOM_YEAR, now - 100, now, now)).toBeNull();
    expect(getCustomRangeError(CUSTOM_YEAR, now - 100, undefined, now)).toBeNull();
    expect(getCustomRangeError(CUSTOM_YEAR, undefined, now, now)).toBeNull();

    expect(getCustomRangeError(CUSTOM_YEAR, now + 1, now, now)).toBe(CustomRangeError.INVERTED);
    expect(getCustomRangeError(CUSTOM_YEAR, now, now, now)).toBe(CustomRangeError.INVERTED);
    expect(getCustomRangeError(CUSTOM_YEAR, now + 1, undefined, now)).toBe(CustomRangeError.START_IN_FUTURE);
  });

  it('should resolve filter payloads for all-time, year/quarter, and custom ranges', () => {
    expect(resolvePeriodFilter(ALL_TIME_YEAR, Quarter.ALL)).toEqual({});
    expect(resolvePeriodFilter(CUSTOM_YEAR, Quarter.ALL, 1700000000, 1705000000)).toEqual({
      fromTimestamp: 1700000000,
      toTimestamp: 1705000000,
    });
    expect(resolvePeriodFilter('2025', Quarter.Q4)).toEqual(getQuarterUtcBounds(2025, Quarter.Q4));
  });

  it('should format UTC range labels for day boundaries, non-day custom times, and unbounded periods', () => {
    const bounds = getQuarterUtcBounds(2025, Quarter.ALL);
    expect(formatUtcRangeLabel(bounds.fromTimestamp, bounds.toTimestamp)).toBe('Jan 1, 2025 – Dec 31, 2025 · UTC');
    expect(formatUtcRangeLabel(bounds.fromTimestamp, undefined)).toBe('Jan 1, 2025 – … · UTC');
    expect(formatUtcRangeLabel(undefined, bounds.toTimestamp)).toBe('… – Dec 31, 2025 · UTC');
    expect(formatUtcRangeLabel(undefined, undefined)).toBeNull();

    const midDayStart = Date.UTC(2025, 4, 15, 14, 30, 0) / 1000;
    const midDayEndWithSeconds = Date.UTC(2025, 4, 20, 18, 5, 45) / 1000;
    expect(formatUtcRangeLabel(midDayStart, midDayEndWithSeconds)).toBe('May 15, 2025 14:30 – May 20, 2025 18:05:45 · UTC');
  });

  it('should format UTC dates, months, and ranges using the active locale with deterministic English fallback', () => {
    const janFirst = new Date(Date.UTC(2025, 0, 1));
    const febFirst = new Date(Date.UTC(2025, 1, 1));
    const bounds = getQuarterUtcBounds(2025, Quarter.ALL);

    const expectedDeDate = new Intl.DateTimeFormat('de', {
      day: 'numeric',
      month: 'short',
      timeZone: 'UTC',
      year: 'numeric',
    }).format(janFirst);
    const expectedFrMonth = new Intl.DateTimeFormat('fr', {
      month: 'long',
      timeZone: 'UTC',
      year: 'numeric',
    }).format(febFirst);
    const expectedElDate = new Intl.DateTimeFormat('el', {
      day: 'numeric',
      month: 'short',
      timeZone: 'UTC',
      year: 'numeric',
    }).format(janFirst);
    const expectedZhMonth = new Intl.DateTimeFormat('zh', {
      month: 'short',
      timeZone: 'UTC',
      year: 'numeric',
    }).format(janFirst);
    const expectedDeRangeEnd = new Intl.DateTimeFormat('de', {
      day: 'numeric',
      month: 'short',
      timeZone: 'UTC',
      year: 'numeric',
    }).format(new Date(bounds.toTimestamp * 1000));

    expect(formatUtcDate(janFirst)).toBe('Jan 1, 2025');
    expect(formatUtcDate(janFirst, '')).toBe('Jan 1, 2025');
    expect(formatUtcDate(janFirst, 'not_a_real_locale_tag!!!')).toBe('Jan 1, 2025');
    expect(formatUtcDate(janFirst, 'de')).toBe(expectedDeDate);
    expect(formatUtcDate(janFirst, 'gr')).toBe(expectedElDate);

    expect(formatUtcMonth(febFirst, { locale: 'en', month: 'long', year: 'numeric' })).toBe('February 2025');
    expect(formatUtcMonth(febFirst, { locale: 'fr', month: 'long', year: 'numeric' })).toBe(expectedFrMonth);
    expect(formatUtcMonth(janFirst, { locale: 'cn', month: 'short', year: 'numeric' })).toBe(expectedZhMonth);
    expect(formatUtcMonth(janFirst, { locale: 'en', month: 'short' })).toBe('Jan');

    expect(formatUtcRangeLabel(bounds.fromTimestamp, bounds.toTimestamp, 'de'))
      .toBe(`${expectedDeDate} – ${expectedDeRangeEnd} · UTC`);
  });

  it('should ignore unrepresentable dates in custom links while keeping the valid bound', () => {
    const from = parsePeriodQuery({ from: '0', to: '8640000000001', year: CUSTOM_YEAR }, '2025');
    expect(serializePeriodQuery(from)).toEqual({ from: '0', year: CUSTOM_YEAR });

    const to = parsePeriodQuery({ from: '9007199254740991', to: '1705000000', year: CUSTOM_YEAR }, '2025');
    expect(serializePeriodQuery(to)).toEqual({ to: '1705000000', year: CUSTOM_YEAR });
  });

  it('should parse, serialize, and merge route query parameters while preserving unrelated keys', () => {
    const midMay2025 = Date.UTC(2025, 4, 15, 0, 0, 0) / 1000;
    const period = (
      year: string,
      quarter: Quarter = Quarter.ALL,
      customStart?: number,
      customEnd?: number,
    ): { customEnd: number | undefined; customStart: number | undefined; quarter: Quarter; year: string } => ({
      customEnd,
      customStart,
      quarter,
      year,
    });

    expect(parsePeriodQuery({}, '2025', midMay2025)).toEqual(period('2025'));
    expect(parsePeriodQuery({ quarter: Quarter.Q3, year: '2024' }, '2025', midMay2025)).toEqual(period('2024', Quarter.Q3));
    expect(parsePeriodQuery({ quarter: Quarter.Q4, year: '2025' }, '2025', midMay2025)).toEqual(period('2025'));
    expect(parsePeriodQuery({ from: '1700000000', to: '1705000000', year: CUSTOM_YEAR }, '2025', midMay2025))
      .toEqual(period(CUSTOM_YEAR, Quarter.ALL, 1700000000, 1705000000));
    expect(parsePeriodQuery({ year: ALL_TIME_YEAR }, '2025', midMay2025).year).toBe(ALL_TIME_YEAR);
    expect(parsePeriodQuery({ year: '1999' }, '2025', midMay2025).year).toBe('2025');

    expect(serializePeriodQuery(period('2024', Quarter.Q2))).toEqual({ quarter: Quarter.Q2, year: '2024' });
    expect(serializePeriodQuery(period(CUSTOM_YEAR, Quarter.ALL, 1700000000, 1705000000)))
      .toEqual({ from: '1700000000', to: '1705000000', year: CUSTOM_YEAR });

    const state = period('2024', Quarter.Q1);
    expect(mergePeriodQuery({ foo: 'bar', from: '1700000000', year: CUSTOM_YEAR }, state)).toEqual({
      changed: true,
      query: { foo: 'bar', quarter: Quarter.Q1, year: '2024' },
    });
    expect(mergePeriodQuery({ foo: 'bar', quarter: Quarter.Q1, year: '2024' }, state).changed).toBe(false);
  });
});
