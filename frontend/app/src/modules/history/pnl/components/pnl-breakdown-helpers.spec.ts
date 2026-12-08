import { makePnlBreakdownRow } from '@test/fixtures/pnl-report';
import { describe, expect, it } from 'vitest';
import {
  buildBreakdownInspectRoute,
  buildCostBasisEventsRoute,
  filterAssetBreakdownRows,
  formatMonthKey,
  hasRowInspectLink,
  isPnlEventCategory,
  PnlBreakdownTab,
} from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import { PnlEventCategory } from '@/modules/history/pnl/types';

describe('pnl-breakdown-helpers', () => {
  it('should identify known PnL event categories and reject unknown strings', () => {
    expect(isPnlEventCategory(PnlEventCategory.DISPOSAL)).toBe(true);
    expect(isPnlEventCategory(PnlEventCategory.STAKING_REWARD)).toBe(true);
    expect(isPnlEventCategory('unknown_category')).toBe(false);
  });

  it('should expose per-row inspect links only on Asset, Location, and Month tabs', () => {
    expect(hasRowInspectLink(PnlBreakdownTab.CATEGORY)).toBe(false);
    expect(hasRowInspectLink(PnlBreakdownTab.ASSET)).toBe(true);
    expect(hasRowInspectLink(PnlBreakdownTab.LOCATION)).toBe(true);
    expect(hasRowInspectLink(PnlBreakdownTab.MONTH)).toBe(true);
  });

  it('should filter asset breakdown rows by raw identifier, resolved symbol, or resolved name', () => {
    const rows = [
      makePnlBreakdownRow({ key: 'ETH' }),
      makePnlBreakdownRow({ key: 'eip155:1/erc20:0xA0b8' }),
      makePnlBreakdownRow({ key: 'BTC' }),
    ];
    const resolveAsset = (id: string): { name?: string; symbol?: string } | null => {
      if (id === 'eip155:1/erc20:0xA0b8')
        return { name: 'USD Coin', symbol: 'USDC' };
      if (id === 'BTC')
        return { name: 'Bitcoin', symbol: 'BTC' };
      return null;
    };

    expect(filterAssetBreakdownRows(rows, '  ', resolveAsset)).toBe(rows);
    expect(filterAssetBreakdownRows(rows, 'usdc', resolveAsset).map(r => r.key)).toEqual(['eip155:1/erc20:0xA0b8']);
    expect(filterAssetBreakdownRows(rows, 'usd coin', resolveAsset).map(r => r.key)).toEqual(['eip155:1/erc20:0xA0b8']);
    expect(filterAssetBreakdownRows(rows, '0xa0b8', resolveAsset).map(r => r.key)).toEqual(['eip155:1/erc20:0xA0b8']);
    expect(filterAssetBreakdownRows(rows, 'eth', resolveAsset).map(r => r.key)).toEqual(['ETH']);
    expect(filterAssetBreakdownRows(rows, 'unknown', resolveAsset)).toEqual([]);
  });

  it('should format valid YYYY-MM UTC keys and fall back to raw key for invalid values', () => {
    expect(formatMonthKey('2025-02')).toBe('February 2025');
    expect(formatMonthKey('2024-12')).toBe('December 2024');
    expect(formatMonthKey('2025-00')).toBe('2025-00');
    expect(formatMonthKey('2025-13')).toBe('2025-13');
    expect(formatMonthKey('invalid')).toBe('invalid');
  });

  it('should build cost basis events routes omitting undefined bounds', () => {
    expect(buildCostBasisEventsRoute({})).toEqual({
      name: '/history/events/',
      query: { overlay: 'cost_basis' },
    });

    expect(buildCostBasisEventsRoute({
      asset: 'ETH',
      fromTimestamp: 1700000000,
    })).toEqual({
      name: '/history/events/',
      query: {
        asset: 'ETH',
        fromTimestamp: '1700000000',
        overlay: 'cost_basis',
      },
    });

    expect(buildCostBasisEventsRoute({
      location: 'kraken',
      toTimestamp: 1700086400,
    })).toEqual({
      name: '/history/events/',
      query: {
        location: 'kraken',
        overlay: 'cost_basis',
        toTimestamp: '1700086400',
      },
    });
  });

  it('should clamp month breakdown bounds including equal single-second bounds and fall back on disjoint or invalid keys', () => {
    const febStart = Math.floor(Date.UTC(2025, 1, 1, 0, 0, 0) / 1000);
    const febEnd = Math.floor(Date.UTC(2025, 2, 1, 0, 0, 0) / 1000) - 1;
    const singleSecond = Math.floor(Date.UTC(2025, 1, 15, 12, 0, 0) / 1000);

    expect(buildBreakdownInspectRoute({
      fromTimestamp: singleSecond,
      row: makePnlBreakdownRow({ key: '2025-02' }),
      tab: PnlBreakdownTab.MONTH,
      toTimestamp: singleSecond,
    })).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: String(singleSecond),
        overlay: 'cost_basis',
        toTimestamp: String(singleSecond),
      },
    });

    // Disjoint period falls back to full month range
    const marchStart = Math.floor(Date.UTC(2025, 2, 1, 0, 0, 0) / 1000);
    const marchEnd = Math.floor(Date.UTC(2025, 3, 1, 0, 0, 0) / 1000) - 1;
    expect(buildBreakdownInspectRoute({
      fromTimestamp: marchStart,
      row: makePnlBreakdownRow({ key: '2025-02' }),
      tab: PnlBreakdownTab.MONTH,
      toTimestamp: marchEnd,
    })).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: String(febStart),
        overlay: 'cost_basis',
        toTimestamp: String(febEnd),
      },
    });

    // Invalid month key preserves caller bounds directly
    expect(buildBreakdownInspectRoute({
      fromTimestamp: 100,
      row: makePnlBreakdownRow({ key: 'not-a-month' }),
      tab: PnlBreakdownTab.MONTH,
      toTimestamp: 200,
    })).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: '100',
        overlay: 'cost_basis',
        toTimestamp: '200',
      },
    });
  });

  it('should add asset or location filters for Asset and Location tabs', () => {
    expect(buildBreakdownInspectRoute({
      fromTimestamp: 10,
      row: makePnlBreakdownRow({ key: 'ETH' }),
      tab: PnlBreakdownTab.ASSET,
      toTimestamp: 20,
    })).toEqual({
      name: '/history/events/',
      query: {
        asset: 'ETH',
        fromTimestamp: '10',
        overlay: 'cost_basis',
        toTimestamp: '20',
      },
    });

    expect(buildBreakdownInspectRoute({
      row: makePnlBreakdownRow({ key: 'kraken' }),
      tab: PnlBreakdownTab.LOCATION,
    })).toEqual({
      name: '/history/events/',
      query: {
        location: 'kraken',
        overlay: 'cost_basis',
      },
    });
  });
});
