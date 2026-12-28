import { makePnlBreakdownRow } from '@test/fixtures/pnl-report';
import { assert, describe, expect, it } from 'vitest';
import { RouterLocationLabelsSchema } from '@/modules/core/table/route';
import {
  buildBreakdownInspectRoute,
  buildCostBasisEventsRoute,
  filterAssetBreakdownRows,
  formatMonthKey,
  isPnlEventCategory,
  PnlBreakdownTab,
} from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import { PnlEventCategory } from '@/modules/history/pnl/types';

describe('pnl-breakdown-helpers', () => {
  it('should preserve account and protocol filters when inspecting an asset', () => {
    expect(buildBreakdownInspectRoute({
      counterparties: ['gas'],
      location: 'arbitrum_one',
      locationLabels: ['alice'],
      rowKey: 'ETH',
      tab: PnlBreakdownTab.ASSET,
    })).toMatchObject({
      query: { asset: 'ETH', counterparties: ['gas'], location: 'arbitrum_one', locationLabels: ['alice'] },
    });
  });

  it('should keep the report account intact when inspecting an asset', () => {
    const route = buildBreakdownInspectRoute({ locationLabels: ['Day, two'], rowKey: 'ETH', tab: PnlBreakdownTab.ASSET });
    assert(typeof route !== 'string');
    expect(RouterLocationLabelsSchema.parse(route.query)).toEqual({ locationLabels: ['Day, two'] });
  });

  it('should identify known PnL event categories and reject unknown strings', () => {
    expect(isPnlEventCategory(PnlEventCategory.DISPOSAL)).toBe(true);
    expect(isPnlEventCategory(PnlEventCategory.STAKING_REWARD)).toBe(true);
    expect(isPnlEventCategory('unknown_category')).toBe(false);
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

  it('should format valid YYYY-MM UTC keys in the active locale and fall back to raw key for invalid values', () => {
    expect(formatMonthKey('2025-02')).toBe('February 2025');
    expect(formatMonthKey('2024-12')).toBe('December 2024');
    expect(formatMonthKey('2025-02', 'de')).toBe('Februar 2025'); // spellchecker:disable-line
    expect(formatMonthKey('2025-02', 'fr')).toBe('février 2025');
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
        inclusiveEndSecond: 'true',
        location: 'kraken',
        overlay: 'cost_basis',
        toTimestamp: '1700086400',
      },
    });
  });

  it('should clamp month breakdown bounds and fall back to full month on equal, disjoint, or invalid keys', () => {
    const febStart = Math.floor(Date.UTC(2025, 1, 1, 0, 0, 0) / 1000);
    const febEnd = Math.floor(Date.UTC(2025, 2, 1, 0, 0, 0) / 1000) - 1;
    const midStart = Math.floor(Date.UTC(2025, 1, 10, 0, 0, 0) / 1000);
    const midEnd = Math.floor(Date.UTC(2025, 1, 20, 23, 59, 59) / 1000);
    const singleSecond = Math.floor(Date.UTC(2025, 1, 15, 12, 0, 0) / 1000);

    // Valid sub-range inside the month clamps to caller bounds
    expect(buildBreakdownInspectRoute({
      fromTimestamp: midStart,
      rowKey: '2025-02',
      tab: PnlBreakdownTab.MONTH,
      toTimestamp: midEnd,
    })).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: String(midStart),
        inclusiveEndSecond: 'true',
        overlay: 'cost_basis',
        toTimestamp: String(midEnd),
      },
    });

    // Equal clamped bounds (single second, start === monthEnd, or end === monthStart) fall back to full month
    const fullFebRoute = {
      name: '/history/events/',
      query: {
        fromTimestamp: String(febStart),
        inclusiveEndSecond: 'true',
        overlay: 'cost_basis',
        toTimestamp: String(febEnd),
      },
    };
    expect(buildBreakdownInspectRoute({
      fromTimestamp: singleSecond,
      rowKey: '2025-02',
      tab: PnlBreakdownTab.MONTH,
      toTimestamp: singleSecond,
    })).toEqual(fullFebRoute);
    expect(buildBreakdownInspectRoute({
      fromTimestamp: febEnd,
      rowKey: '2025-02',
      tab: PnlBreakdownTab.MONTH,
      toTimestamp: febEnd + 86400,
    })).toEqual(fullFebRoute);
    expect(buildBreakdownInspectRoute({
      fromTimestamp: febStart - 86400,
      rowKey: '2025-02',
      tab: PnlBreakdownTab.MONTH,
      toTimestamp: febStart,
    })).toEqual(fullFebRoute);

    // Disjoint period falls back to full month range
    const marchStart = Math.floor(Date.UTC(2025, 2, 1, 0, 0, 0) / 1000);
    const marchEnd = Math.floor(Date.UTC(2025, 3, 1, 0, 0, 0) / 1000) - 1;
    expect(buildBreakdownInspectRoute({
      fromTimestamp: marchStart,
      rowKey: '2025-02',
      tab: PnlBreakdownTab.MONTH,
      toTimestamp: marchEnd,
    })).toEqual(fullFebRoute);

    // Invalid month key preserves caller bounds directly
    expect(buildBreakdownInspectRoute({
      fromTimestamp: 100,
      rowKey: 'not-a-month',
      tab: PnlBreakdownTab.MONTH,
      toTimestamp: 200,
    })).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: '100',
        inclusiveEndSecond: 'true',
        overlay: 'cost_basis',
        toTimestamp: '200',
      },
    });
  });

  it('should add asset or location filters for Asset and Location tabs', () => {
    expect(buildBreakdownInspectRoute({
      fromTimestamp: 10,
      rowKey: 'ETH',
      tab: PnlBreakdownTab.ASSET,
      toTimestamp: 20,
    })).toEqual({
      name: '/history/events/',
      query: {
        asset: 'ETH',
        fromTimestamp: '10',
        inclusiveEndSecond: 'true',
        overlay: 'cost_basis',
        toTimestamp: '20',
      },
    });

    expect(buildBreakdownInspectRoute({
      rowKey: 'kraken',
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
