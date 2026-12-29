import { describe, expect, it } from 'vitest';
import { BalanceType } from '@/modules/balances/types/balances';
import { type BalanceSnapshot, BalanceSnapshotSchema, type LocationDataSnapshot, LocationDataSnapshotSchema, type Snapshot } from '@/modules/dashboard/snapshots';
import {
  assetsTotal,
  getTotalEntry,
  getTotalValue,
  listedNetWorth,
  locationsTotal,
  signedUsdValue,
  TOTAL_LOCATION,
} from '@/modules/dashboard/snapshots/utils/snapshot-totals';

interface BalanceOptions {
  usdValue: string;
  category?: BalanceType;
  assetIdentifier?: string;
  amount?: string;
}

function balance(options: BalanceOptions): BalanceSnapshot {
  return BalanceSnapshotSchema.parse({
    amount: options.amount ?? '1',
    assetIdentifier: options.assetIdentifier ?? 'ETH',
    category: options.category ?? BalanceType.ASSET,
    timestamp: 1700000000,
    usdValue: options.usdValue,
  });
}

function location(loc: string, usdValue: string): LocationDataSnapshot {
  return LocationDataSnapshotSchema.parse({ location: loc, timestamp: 1700000000, usdValue });
}

describe('modules/dashboard/snapshots/utils/snapshot-totals', () => {
  it('should add assets and subtract liabilities in signedUsdValue', () => {
    expect(signedUsdValue(balance({ category: BalanceType.ASSET, usdValue: '100' })).toNumber()).toBe(100);
    expect(signedUsdValue(balance({ category: BalanceType.LIABILITY, usdValue: '30' })).toNumber()).toBe(-30);
  });

  it('should net assets against liabilities in assetsTotal', () => {
    const snapshot = [
      balance({ category: BalanceType.ASSET, usdValue: '100' }),
      balance({ category: BalanceType.ASSET, usdValue: '50' }),
      balance({ category: BalanceType.LIABILITY, usdValue: '30' }),
    ];
    expect(assetsTotal(snapshot).toNumber()).toBe(120);
  });

  it('should return zero from assetsTotal for an empty snapshot', () => {
    expect(assetsTotal([]).toNumber()).toBe(0);
  });

  it('should sum only non-total rows in locationsTotal', () => {
    const rows = [
      location('blockchain', '70'),
      location('kraken', '50'),
      location(TOTAL_LOCATION, '120'),
    ];
    expect(locationsTotal(rows).toNumber()).toBe(120);
  });

  it('should find the total entry and read its value', () => {
    const rows = [location('kraken', '50'), location(TOTAL_LOCATION, '120')];
    expect(getTotalEntry(rows)?.usdValue.toNumber()).toBe(120);
    expect(getTotalValue(rows).toNumber()).toBe(120);
  });

  it('should return zero from getTotalValue when there is no total row', () => {
    expect(getTotalValue([location('kraken', '50')]).toNumber()).toBe(0);
    expect(getTotalEntry([location('kraken', '50')])).toBeUndefined();
  });

  describe('listedNetWorth', () => {
    const snapshot: Snapshot = {
      balancesSnapshot: [
        balance({ assetIdentifier: 'ETH', usdValue: '100' }),
        balance({ assetIdentifier: 'SPAM', usdValue: '1000' }),
        balance({ assetIdentifier: 'DEBT', category: BalanceType.LIABILITY, usdValue: '20' }),
        balance({ assetIdentifier: '_nft_0xabc_1', usdValue: '50' }),
        balance({ assetIdentifier: '_nft_0xabc_3', category: BalanceType.LIABILITY, usdValue: '10' }),
        balance({ assetIdentifier: '_nft_0xabc_2', usdValue: '5' }),
      ],
      locationDataSnapshot: [location(TOTAL_LOCATION, '1125')],
    };
    const ignored = new Set<string>(['SPAM', 'DEBT', '_nft_0xabc_2']);
    const isIgnored = (identifier: string): boolean => ignored.has(identifier);

    it('should keep legacy and token position balances when excluding collectibles', () => {
      const result = listedNetWorth({
        balancesSnapshot: [
          balance({ assetIdentifier: '_nft_0xC36442b4a4522E871399CD717aBDD847Ab11FE88_8', usdValue: '10' }),
          balance({ assetIdentifier: 'eip155:8453/erc721:0x827922686190790b37229fd06084350E74485b72/9', usdValue: '20' }),
          balance({ assetIdentifier: '_nft_0xabc_1', usdValue: '30' }),
        ],
        locationDataSnapshot: [location(TOTAL_LOCATION, '60')],
      }, { includeNfts: false, isIgnored });
      expect(result.value.toNumber()).toBe(30);
    });

    it('should count only finite prices in the exclusions of an imported snapshot', () => {
      const result = listedNetWorth({
        balancesSnapshot: [
          balance({ assetIdentifier: 'ETH', usdValue: '200' }),
          balance({ assetIdentifier: 'SPAM', usdValue: '0.1' }),
          balance({ assetIdentifier: '_nft_0xabc_2', usdValue: 'NaN' }),
          balance({ assetIdentifier: '_nft_0xabc_1', usdValue: 'Infinity' }),
        ],
        locationDataSnapshot: [location(TOTAL_LOCATION, '200.1')],
      }, { includeNfts: false, isIgnored });

      expect(result.ignored.toNumber()).toBe(0.1);
      expect(result.nfts.toNumber()).toBe(0);
      expect(result.value.toNumber()).toBe(200);
    });

    it('should subtract ignored assets and add back ignored liabilities', () => {
      const listed = listedNetWorth(snapshot, { includeNfts: true, isIgnored });
      // 1125 - (1000 - 20 + 5)
      expect(listed.value.toNumber()).toBe(140);
      expect(listed.ignored.toNumber()).toBe(985);
      expect(listed.nfts.toNumber()).toBe(0);
    });

    it('should also subtract NFTs left out of net value, but not an ignored one twice', () => {
      const listed = listedNetWorth(snapshot, { includeNfts: false, isIgnored });
      // 1125 - 985 - 40
      expect(listed.value.toNumber()).toBe(100);
      expect(listed.nfts.toNumber()).toBe(40);
    });

    it('should equal the stored total when nothing is left out', () => {
      const listed = listedNetWorth(snapshot, { includeNfts: true, isIgnored: () => false });
      expect(listed.value.toNumber()).toBe(1125);
    });
  });
});
