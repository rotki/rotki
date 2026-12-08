import { describe, expect, it } from 'vitest';
import {
  ALL_TIME_YEAR,
  CUSTOM_YEAR,
  CustomRangeError,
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

describe('pnl period helpers', () => {
  it('should split recent five years and older years back to 2009 in UTC', () => {
    const now = new Date('2025-06-15T12:00:00Z');
    expect(getRecentYears(now)).toEqual(['2025', '2024', '2023', '2022', '2021']);
    expect(getOlderYears(now)).toEqual([
      '2020',
      '2019',
      '2018',
      '2017',
      '2016',
      '2015',
      '2014',
      '2013',
      '2012',
      '2011',
      '2010',
      '2009',
    ]);
  });

  it('should compute exact inclusive UTC bounds for full years and leap-year Q1', () => {
    expect(getQuarterUtcBounds(2024, Quarter.Q1)).toEqual({
      fromTimestamp: Math.floor(Date.UTC(2024, 0, 1, 0, 0, 0) / 1000),
      toTimestamp: Math.floor(Date.UTC(2024, 2, 31, 23, 59, 59) / 1000),
    });
    expect(getQuarterUtcBounds(2025, Quarter.ALL)).toEqual({
      fromTimestamp: Math.floor(Date.UTC(2025, 0, 1, 0, 0, 0) / 1000),
      toTimestamp: Math.floor(Date.UTC(2025, 11, 31, 23, 59, 59) / 1000),
    });
    expect(getQuarterUtcBounds(2025, Quarter.Q2)).toEqual({
      fromTimestamp: Math.floor(Date.UTC(2025, 3, 1, 0, 0, 0) / 1000),
      toTimestamp: Math.floor(Date.UTC(2025, 5, 30, 23, 59, 59) / 1000),
    });
  });

  it('should identify future quarters relative to a UTC timestamp', () => {
    const midMay2025 = Math.floor(Date.UTC(2025, 4, 15, 0, 0, 0) / 1000);

    expect(isQuarterInFuture('2025', Quarter.Q1, midMay2025)).toBe(false);
    expect(isQuarterInFuture('2025', Quarter.Q2, midMay2025)).toBe(false);
    expect(isQuarterInFuture('2025', Quarter.Q3, midMay2025)).toBe(true);
    expect(isQuarterInFuture('2025', Quarter.Q4, midMay2025)).toBe(true);
    expect(isQuarterInFuture(ALL_TIME_YEAR, Quarter.Q4, midMay2025)).toBe(false);
    expect(isQuarterInFuture(CUSTOM_YEAR, Quarter.Q4, midMay2025)).toBe(false);
  });

  it('should detect when unprocessed history starts strictly after the selected period end', () => {
    const periodEndSeconds = 1735689599;
    const periodEndMs = periodEndSeconds * 1000;

    expect(isStaleAfterPeriod(null, periodEndSeconds)).toBe(false);
    expect(isStaleAfterPeriod(undefined, periodEndSeconds)).toBe(false);
    expect(isStaleAfterPeriod(0, periodEndSeconds)).toBe(false);
    expect(isStaleAfterPeriod(-1000, periodEndSeconds)).toBe(false);
    expect(isStaleAfterPeriod(Number.NaN, periodEndSeconds)).toBe(false);
    expect(isStaleAfterPeriod(Number.POSITIVE_INFINITY, periodEndSeconds)).toBe(false);
    expect(isStaleAfterPeriod(periodEndMs + 1, undefined)).toBe(false);

    expect(isStaleAfterPeriod(periodEndMs, periodEndSeconds)).toBe(false);
    expect(isStaleAfterPeriod(periodEndMs - 1, periodEndSeconds)).toBe(false);
    expect(isStaleAfterPeriod(periodEndMs + 1, periodEndSeconds)).toBe(true);
    expect(isStaleAfterPeriod(periodEndMs + 60_000, periodEndSeconds)).toBe(true);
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

    const midDayStart = Math.floor(Date.UTC(2025, 4, 15, 14, 30, 0) / 1000);
    const midDayEndWithSeconds = Math.floor(Date.UTC(2025, 4, 20, 18, 5, 45) / 1000);
    expect(formatUtcRangeLabel(midDayStart, midDayEndWithSeconds)).toBe('May 15, 2025 14:30 – May 20, 2025 18:05:45 · UTC');
  });

  it('should parse, serialize, and merge route query parameters while preserving unrelated keys', () => {
    const midMay2025 = Math.floor(Date.UTC(2025, 4, 15, 0, 0, 0) / 1000);

    expect(parsePeriodQuery({}, '2025', midMay2025)).toEqual({
      customEnd: undefined,
      customStart: undefined,
      quarter: Quarter.ALL,
      year: '2025',
    });
    expect(parsePeriodQuery({ quarter: Quarter.Q3, year: '2024' }, '2025', midMay2025)).toEqual({
      customEnd: undefined,
      customStart: undefined,
      quarter: Quarter.Q3,
      year: '2024',
    });
    expect(parsePeriodQuery({ quarter: Quarter.Q4, year: '2025' }, '2025', midMay2025)).toEqual({
      customEnd: undefined,
      customStart: undefined,
      quarter: Quarter.ALL,
      year: '2025',
    });
    expect(parsePeriodQuery({ from: '1700000000', to: '1705000000', year: CUSTOM_YEAR }, '2025', midMay2025)).toEqual({
      customEnd: 1705000000,
      customStart: 1700000000,
      quarter: Quarter.ALL,
      year: CUSTOM_YEAR,
    });
    expect(parsePeriodQuery({ year: ALL_TIME_YEAR }, '2025', midMay2025).year).toBe(ALL_TIME_YEAR);
    expect(parsePeriodQuery({ year: '1999' }, '2025', midMay2025).year).toBe('2025');

    expect(serializePeriodQuery({ customEnd: undefined, customStart: undefined, quarter: Quarter.Q2, year: '2024' })).toEqual({
      quarter: Quarter.Q2,
      year: '2024',
    });
    expect(serializePeriodQuery({ customEnd: 1705000000, customStart: 1700000000, quarter: Quarter.ALL, year: CUSTOM_YEAR })).toEqual({
      from: '1700000000',
      to: '1705000000',
      year: CUSTOM_YEAR,
    });

    const merged = mergePeriodQuery(
      { foo: 'bar', from: '1700000000', year: CUSTOM_YEAR },
      { customEnd: undefined, customStart: undefined, quarter: Quarter.Q1, year: '2024' },
    );
    expect(merged).toEqual({
      changed: true,
      query: { foo: 'bar', quarter: Quarter.Q1, year: '2024' },
    });

    const unchanged = mergePeriodQuery(
      { foo: 'bar', quarter: Quarter.Q1, year: '2024' },
      { customEnd: undefined, customStart: undefined, quarter: Quarter.Q1, year: '2024' },
    );
    expect(unchanged.changed).toBe(false);
  });
});
