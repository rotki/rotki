import type { PnlBreakdownRow } from '@/modules/history/pnl/types';
import { BigNumber, Zero } from '@rotki/common';
import { makePnlBreakdownRow } from '@test/fixtures/pnl-report';
import { describe, expect, it } from 'vitest';
import { buildPnlChartBars, chartLabelStep, computeTaxableSplit, formatFiatText } from '@/modules/history/pnl/pnl-chart';
import { formatUtcMonth } from '@/modules/history/pnl/pnl-period';

function row(key: string, realized: string, taxfree = '0', numEvents = 1): PnlBreakdownRow {
  return makePnlBreakdownRow({
    key,
    numEvents,
    realizedPnl: BigNumber(realized),
    taxfreePnl: BigNumber(taxfree),
  });
}

describe('pnl chart helpers', () => {
  it('should scale mixed positive and negative bars proportionally against their respective sides', () => {
    const result = buildPnlChartBars([
      row('2025-01', '1000', '0', 3),
      row('2025-02', '-500', '0', 2),
      row('2025-03', '-250', '0', 1),
      row('2025-04', '0', '0', 1),
      row('2025-05', '1', '0', 1),
    ]);

    expect(result.groupedByYear).toBe(false);
    expect(result.positiveSharePercent).toBe(66.67);
    expect(result.maxPositive.toString()).toBe('1000');
    expect(result.minNegative.toString()).toBe('-500');
    expect(result.bars.map(b => ({ height: b.heightPercent, key: b.key, pos: b.isPositive, short: b.shortLabel }))).toEqual([
      { height: 100, key: '2025-01', pos: true, short: 'Jan' },
      { height: 100, key: '2025-02', pos: false, short: 'Feb' },
      { height: 50, key: '2025-03', pos: false, short: 'Mar' },
      { height: 0, key: '2025-04', pos: true, short: 'Apr' },
      { height: 4, key: '2025-05', pos: true, short: 'May' },
    ]);
  });

  it('should allocate full height to one side for all-positive or all-negative series and handle all-zero and extreme ratios', () => {
    const allPositive = buildPnlChartBars([row('2025-01', '1000'), row('2025-02', '250')]);
    expect(allPositive.positiveSharePercent).toBe(100);
    expect(allPositive.maxPositive.toString()).toBe('1000');
    expect(allPositive.minNegative.isZero()).toBe(true);
    expect(allPositive.bars.map(b => b.heightPercent)).toEqual([100, 25]);

    const allNegative = buildPnlChartBars([row('2025-01', '-400'), row('2025-02', '-100')]);
    expect(allNegative.positiveSharePercent).toBe(0);
    expect(allNegative.maxPositive.isZero()).toBe(true);
    expect(allNegative.minNegative.toString()).toBe('-400');
    expect(allNegative.bars.map(b => b.heightPercent)).toEqual([100, 25]);

    const allZero = buildPnlChartBars([row('2025-01', '0'), row('2025-02', '0')]);
    expect(allZero.positiveSharePercent).toBe(50);
    expect(allZero.bars.map(b => b.heightPercent)).toEqual([0, 0]);

    const extremePositive = buildPnlChartBars([row('2025-01', '10000'), row('2025-02', '-1')]);
    expect(extremePositive.positiveSharePercent).toBe(96);

    const extremeNegative = buildPnlChartBars([row('2025-01', '1'), row('2025-02', '-10000')]);
    expect(extremeNegative.positiveSharePercent).toBe(4);
  });

  it('should fill missing months between first and last month keys including across year boundaries', () => {
    const sameYear = buildPnlChartBars([
      row('2025-01', '100', '0', 2),
      row('2025-03', '-50', '0', 1),
    ]);
    expect(sameYear.groupedByYear).toBe(false);
    expect(sameYear.bars.map(b => ({ key: b.key, numEvents: b.numEvents, total: b.totalPnl.toString() }))).toEqual([
      { key: '2025-01', numEvents: 2, total: '100' },
      { key: '2025-02', numEvents: 0, total: '0' },
      { key: '2025-03', numEvents: 1, total: '-50' },
    ]);

    const crossYear = buildPnlChartBars([
      row('2024-11', '250', '0', 2),
      row('2025-02', '-125', '0', 1),
    ]);
    expect(crossYear.groupedByYear).toBe(false);
    expect(crossYear.bars.map(b => ({ key: b.key, label: b.label, numEvents: b.numEvents, shortLabel: b.shortLabel }))).toEqual([
      {
        key: '2024-11',
        label: formatUtcMonth(new Date(Date.UTC(2024, 10, 1)), { month: 'short', year: 'numeric' }),
        numEvents: 2,
        shortLabel: formatUtcMonth(new Date(Date.UTC(2024, 10, 1)), { month: 'short', year: '2-digit' }),
      },
      {
        key: '2024-12',
        label: formatUtcMonth(new Date(Date.UTC(2024, 11, 1)), { month: 'short', year: 'numeric' }),
        numEvents: 0,
        shortLabel: formatUtcMonth(new Date(Date.UTC(2024, 11, 1)), { month: 'short', year: '2-digit' }),
      },
      {
        key: '2025-01',
        label: formatUtcMonth(new Date(Date.UTC(2025, 0, 1)), { month: 'short', year: 'numeric' }),
        numEvents: 0,
        shortLabel: formatUtcMonth(new Date(Date.UTC(2025, 0, 1)), { month: 'short', year: '2-digit' }),
      },
      {
        key: '2025-02',
        label: formatUtcMonth(new Date(Date.UTC(2025, 1, 1)), { month: 'short', year: 'numeric' }),
        numEvents: 1,
        shortLabel: formatUtcMonth(new Date(Date.UTC(2025, 1, 1)), { month: 'short', year: '2-digit' }),
      },
    ]);

    const singleMonth = buildPnlChartBars([row('2025-06', '42', '0', 1)]);
    expect(singleMonth.bars.map(b => b.key)).toEqual(['2025-06']);

    expect(buildPnlChartBars([])).toEqual({
      bars: [],
      groupedByYear: false,
      maxPositive: Zero,
      minNegative: Zero,
      positiveSharePercent: 50,
    });
  });

  it('should aggregate into yearly bars and fill missing years when the span exceeds 24 months', () => {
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

    const sparseMultiYear = buildPnlChartBars([
      row('2021-01', '100'),
      row('2025-01', '200'),
    ]);
    expect(sparseMultiYear.groupedByYear).toBe(true);
    expect(sparseMultiYear.bars.map(b => ({ key: b.key, numEvents: b.numEvents, total: b.totalPnl.toString() }))).toEqual([
      { key: '2021', numEvents: 1, total: '100' },
      { key: '2022', numEvents: 0, total: '0' },
      { key: '2023', numEvents: 0, total: '0' },
      { key: '2024', numEvents: 0, total: '0' },
      { key: '2025', numEvents: 1, total: '200' },
    ]);
  });

  it('should format monthly chart labels in the requested locale using UTC', () => {
    const german = buildPnlChartBars([row('2024-12', '100'), row('2025-03', '50')], 'de');
    expect(german.bars[0].label).toBe(formatUtcMonth(new Date(Date.UTC(2024, 11, 1)), { locale: 'de', month: 'short', year: 'numeric' }));
    expect(german.bars[0].shortLabel).toBe(formatUtcMonth(new Date(Date.UTC(2024, 11, 1)), { locale: 'de', month: 'short', year: '2-digit' }));
    expect(german.bars[3].label).toBe(formatUtcMonth(new Date(Date.UTC(2025, 2, 1)), { locale: 'de', month: 'short', year: 'numeric' }));
    expect(german.bars[0].label).not.toBe('Dec 2024');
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

  it('should format plain-text fiat values matching FiatDisplay rounding, symbol placement, and abbreviation', () => {
    const baseOptions = {
      abbreviate: false,
      currencyLocation: 'after' as const,
      currencySymbol: '$',
      decimalSeparator: '.',
      precision: 2,
      roundingMode: BigNumber.ROUND_DOWN,
      thousandSeparator: ',',
    };

    expect(formatFiatText(BigNumber('-42.067'), baseOptions)).toBe('-42.06 $');
    expect(formatFiatText(BigNumber('300'), { ...baseOptions, currencySymbol: '€', includePlus: true })).toBe('+300.00 €');
    expect(formatFiatText(BigNumber('300'), { ...baseOptions, currencyLocation: 'before', includePlus: true })).toBe('$ +300.00');
    expect(formatFiatText(BigNumber('12500'), { ...baseOptions, abbreviate: true, precision: 1 })).toBe('12.5 k $');
    expect(formatFiatText(Zero, { ...baseOptions, includePlus: true, precision: 0 })).toBe('0 $');
    expect(formatFiatText(BigNumber(Number.NaN), baseOptions)).toBe('-');
  });

  it('should compute taxable vs tax-free split only for positive tax-free gains with non-negative taxable PnL', () => {
    expect(computeTaxableSplit(BigNumber('500'), Zero)).toBeNull();
    expect(computeTaxableSplit(BigNumber('300'), BigNumber('100'))).toEqual({
      taxablePercent: 75,
      taxfreePercent: 25,
    });
    expect(computeTaxableSplit(Zero, BigNumber('100'))).toEqual({
      taxablePercent: 0,
      taxfreePercent: 100,
    });
    expect(computeTaxableSplit(Zero, BigNumber('-60'))).toBeNull();
    expect(computeTaxableSplit(BigNumber('-300'), BigNumber('-100'))).toBeNull();
    expect(computeTaxableSplit(BigNumber('-9000'), BigNumber('1000'))).toBeNull();
    expect(computeTaxableSplit(BigNumber('9000'), BigNumber('-1000'))).toBeNull();
  });

  it('should thin bar labels only when slots get narrower than a label', () => {
    expect(chartLabelStep(17, 0)).toBe(1);
    expect(chartLabelStep(0, 600)).toBe(1);
    expect(chartLabelStep(12, 701)).toBe(1);
    expect(chartLabelStep(17, 701)).toBe(2);
    expect(chartLabelStep(17, 300)).toBe(3);
    expect(chartLabelStep(24, 500)).toBe(3);
  });
});
