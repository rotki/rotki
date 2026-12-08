import type { PnlBreakdownRow } from '@/modules/history/pnl/types';
import { BigNumber, Zero } from '@rotki/common';
import { makePnlBreakdownRow } from '@test/fixtures/pnl-report';
import { describe, expect, it } from 'vitest';
import { buildPnlChartBars, computeTaxableSplit } from '@/modules/history/pnl/pnl-chart';

function row(key: string, realized: string, taxfree = '0', numEvents = 1): PnlBreakdownRow {
  return makePnlBreakdownRow({
    key,
    numEvents,
    realizedPnl: BigNumber(realized),
    taxfreePnl: BigNumber(taxfree),
  });
}

describe('pnl chart helpers', () => {
  it('should scale positive and negative monthly bars relative to the largest magnitude', () => {
    const { bars, groupedByYear } = buildPnlChartBars([
      row('2025-01', '1000', '0', 3),
      row('2025-02', '-500', '0', 2),
      row('2025-03', '0', '0', 1),
      row('2025-04', '1', '0', 1),
    ]);

    expect(groupedByYear).toBe(false);
    expect(bars.map(b => ({ height: b.heightPercent, key: b.key, pos: b.isPositive, short: b.shortLabel }))).toEqual([
      { height: 100, key: '2025-01', pos: true, short: 'Jan' },
      { height: 50, key: '2025-02', pos: false, short: 'Feb' },
      { height: 0, key: '2025-03', pos: true, short: 'Mar' },
      { height: 4, key: '2025-04', pos: true, short: 'Apr' },
    ]);
  });

  it('should aggregate into yearly bars when the period spans more than 24 months', () => {
    const months: PnlBreakdownRow[] = [];
    for (let y = 2023; y <= 2025; y++) {
      for (let m = 1; m <= 9; m++) {
        months.push(row(`${y}-${String(m).padStart(2, '0')}`, y === 2024 ? '-100' : '100', '10', 2));
      }
    }

    const { bars, groupedByYear } = buildPnlChartBars(months);

    expect(groupedByYear).toBe(true);
    expect(bars.map(b => b.key)).toEqual(['2023', '2024', '2025']);
    expect(bars[0].totalPnl.toString()).toBe('990');
    expect(bars[0].numEvents).toBe(18);
    expect(bars[1].totalPnl.toString()).toBe('-810');
    expect(bars[1].isPositive).toBe(false);
  });

  it('should include two-digit year suffixes when monthly bars span multiple years and handle empty input', () => {
    expect(buildPnlChartBars([])).toEqual({ bars: [], groupedByYear: false });

    const { bars, groupedByYear } = buildPnlChartBars([
      row('2024-12', '250'),
      row('2025-01', '-125'),
    ]);
    expect(groupedByYear).toBe(false);
    expect(bars.map(b => ({ label: b.label, shortLabel: b.shortLabel }))).toEqual([
      { label: 'Dec 2024', shortLabel: 'Dec \'24' },
      { label: 'Jan 2025', shortLabel: 'Jan \'25' },
    ]);
  });

  it('should preserve fallback unknown month keys without slicing them or forcing multi-year suffixes', () => {
    const monthly = buildPnlChartBars([
      row('2025-01', '100'),
      row('unknown', '50'),
    ]);
    expect(monthly.bars.map(b => ({ key: b.key, label: b.label, shortLabel: b.shortLabel }))).toEqual([
      { key: '2025-01', label: 'Jan 2025', shortLabel: 'Jan' },
      { key: 'unknown', label: 'unknown', shortLabel: 'unknown' },
    ]);

    const manyMonths = Array.from({ length: 25 }, (_, i) => {
      const year = 2023 + Math.floor(i / 12);
      const month = String((i % 12) + 1).padStart(2, '0');
      return row(`${year}-${month}`, '10');
    });
    manyMonths.push(row('unknown', '25'));

    const yearly = buildPnlChartBars(manyMonths);
    expect(yearly.groupedByYear).toBe(true);
    expect(yearly.bars.map(b => b.key)).toEqual(['2023', '2024', '2025', 'unknown']);
  });

  it('should compute taxable vs tax-free percentage split and return null when tax-free is zero or signs oppose', () => {
    expect(computeTaxableSplit(BigNumber('500'), Zero)).toBeNull();
    expect(computeTaxableSplit(BigNumber('300'), BigNumber('100'))).toEqual({
      taxablePercent: 75,
      taxfreePercent: 25,
    });
    expect(computeTaxableSplit(BigNumber('-300'), BigNumber('-100'))).toEqual({
      taxablePercent: 75,
      taxfreePercent: 25,
    });
    expect(computeTaxableSplit(Zero, BigNumber('100'))).toEqual({
      taxablePercent: 0,
      taxfreePercent: 100,
    });
    expect(computeTaxableSplit(BigNumber('-9000'), BigNumber('1000'))).toBeNull();
    expect(computeTaxableSplit(BigNumber('9000'), BigNumber('-1000'))).toBeNull();
  });
});
