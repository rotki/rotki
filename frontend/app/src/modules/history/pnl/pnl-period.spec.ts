import { describe, expect, it } from 'vitest';
import {
  ALL_TIME_YEAR,
  buildPeriodSlug,
  CUSTOM_YEAR,
  formatUtcRangeLabel,
  getOlderYears,
  getQuarterUtcBounds,
  getRecentYears,
  isQuarterInFuture,
  resolvePeriodFilter,
} from '@/modules/history/pnl/pnl-period';
import { Quarter } from '@/modules/settings/types/frontend-settings';

describe('pnl period helpers', () => {
  it('should split recent five years and older years back to 2016 in UTC', () => {
    const now = new Date('2025-06-15T12:00:00Z');
    expect(getRecentYears(now)).toEqual(['2025', '2024', '2023', '2022', '2021']);
    expect(getOlderYears(now)).toEqual(['2020', '2019', '2018', '2017', '2016']);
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

  it('should resolve filter payloads for all-time, year/quarter, and custom ranges', () => {
    expect(resolvePeriodFilter(ALL_TIME_YEAR, Quarter.ALL)).toEqual({});
    expect(resolvePeriodFilter(CUSTOM_YEAR, Quarter.ALL, 1700000000, 1705000000)).toEqual({
      fromTimestamp: 1700000000,
      toTimestamp: 1705000000,
    });
    expect(resolvePeriodFilter('2025', Quarter.Q4)).toEqual(getQuarterUtcBounds(2025, Quarter.Q4));
  });

  it('should format UTC range labels for bounded, half-open, and unbounded periods', () => {
    const bounds = getQuarterUtcBounds(2025, Quarter.ALL);
    expect(formatUtcRangeLabel(bounds.fromTimestamp, bounds.toTimestamp)).toBe('Jan 1, 2025 – Dec 31, 2025 · UTC');
    expect(formatUtcRangeLabel(bounds.fromTimestamp, undefined)).toBe('Jan 1, 2025 – … · UTC');
    expect(formatUtcRangeLabel(undefined, bounds.toTimestamp)).toBe('… – Dec 31, 2025 · UTC');
    expect(formatUtcRangeLabel(undefined, undefined)).toBeNull();
  });

  it('should build backend-compatible export period slugs from UTC bounds', () => {
    const customStart = Math.floor(Date.UTC(2025, 0, 10) / 1000);
    const customEnd = Math.floor(Date.UTC(2025, 5, 20) / 1000);

    expect(buildPeriodSlug({})).toBe('all_time');
    expect(buildPeriodSlug(getQuarterUtcBounds(2025, Quarter.ALL))).toBe('2025');
    expect(buildPeriodSlug(getQuarterUtcBounds(2025, Quarter.Q3))).toBe('20250701_to_20250930');
    expect(buildPeriodSlug({ fromTimestamp: customStart, toTimestamp: customEnd })).toBe('20250110_to_20250620');
    expect(buildPeriodSlug({ fromTimestamp: customStart })).toBe('from_20250110');
    expect(buildPeriodSlug({ toTimestamp: customEnd })).toBe('until_20250620');
  });
});
