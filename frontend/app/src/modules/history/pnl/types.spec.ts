import { describe, expect, it } from 'vitest';
import {
  ALL_PNL_EXPORT_FILES,
  DEFAULT_PNL_EXPORT_FILES,
  PnlEventCategory,
  PnlExportFile,
  PnlReportSummarySchema,
  PnlRuleScope,
} from '@/modules/history/pnl/types';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

const baseRawSummary = {
  appliedRules: [
    {
      accountingTreatment: 'swap',
      countCostBasisPnl: true,
      countEntireAmountSpend: false,
      counterparty: 'uniswap_v3',
      eventIds: null,
      eventSubtype: 'spend',
      eventType: 'trade',
      identifier: 10,
      matchedEvents: 4,
      pnlImpact: '1234.567890123456789',
      scope: PnlRuleScope.PROTOCOL,
      taxable: true,
    },
  ],
  breakdowns: {
    byAsset: [
      {
        basisRemoved: '1000',
        key: 'ETH',
        numEvents: 2,
        numUnpricedEvents: 0,
        proceeds: '1500.5',
        realizedPnl: '500.5',
        taxfreePnl: '0',
        totalPnl: '500.5',
      },
    ],
    byCategory: [
      {
        basisRemoved: '1000',
        key: PnlEventCategory.DISPOSAL,
        numEvents: 2,
        numUnpricedEvents: 1,
        proceeds: '1500.5',
        realizedPnl: '500.5',
        taxfreePnl: '0',
        totalPnl: '500.5',
      },
    ],
    byLocation: [],
    byMonth: [],
  },
  exportCounts: {
    acquisitions_and_transfers: 8,
    lot_disposals: 3,
    pnl_events: 2,
    rules_and_settings: 14,
    summary: 6,
  },
  health: {
    openDataIssues: {
      byKind: { negative_balance: 1, unmatched_bridge: 2 },
      total: 3,
    },
    stale: false,
    unprocessedFromTs: null,
  },
  insights: {
    deductibleFees: '-12.34',
    largestLoss: null,
    topGainer: { asset: 'ETH', totalPnl: '500.5' },
  },
  method: CostBasisMethod.FIFO,
  profitCurrency: 'USD',
  settings: {
    costBasisMethod: CostBasisMethod.FIFO,
    ethStakingTaxableAfterWithdrawalEnabled: false,
    includeCrypto2crypto: true,
    includeFeesInCostBasis: true,
    includeGasCosts: true,
    mainCurrency: 'USD',
    taxfreeAfterPeriod: 31536000,
    treatEth2AsEth: true,
  },
  totals: {
    basisRemoved: '1000',
    disposalsTaxablePnl: '500.5',
    feesTaxablePnl: '-12.34',
    incomeTaxablePnl: '20',
    lotsConsumedCount: 3,
    numEvents: 4,
    numUnpricedEvents: 1,
    proceeds: '1500.5',
    taxablePnl: '508.16',
    taxfreeLotsCount: 1,
    taxfreePnl: '100',
    totalPnl: '608.16',
  },
  unruledEventsCount: 1,
};

describe('pnl report summary schema', () => {
  it('should parse numeric strings as full-precision BigNumbers and preserve enum map keys', () => {
    const parsed = PnlReportSummarySchema.parse(baseRawSummary);

    expect(parsed.appliedRules[0].pnlImpact.toString()).toBe('1234.567890123456789');
    expect(parsed.totals.totalPnl.toString()).toBe('608.16');
    expect(parsed.insights.topGainer?.totalPnl.toString()).toBe('500.5');
    expect(parsed.insights.largestLoss).toBeNull();
    expect(parsed.health.openDataIssues.byKind).toEqual({ negative_balance: 1, unmatched_bridge: 2 });
    expect(parsed.exportCounts[PnlExportFile.ACQUISITIONS_AND_TRANSFERS]).toBe(8);
  });

  it('should reject an unknown cost basis method or rule scope', () => {
    const badMethod = { ...baseRawSummary, method: 'unknown' };
    expect(() => PnlReportSummarySchema.parse(badMethod)).toThrow();

    const badScope = {
      ...baseRawSummary,
      appliedRules: [{ ...baseRawSummary.appliedRules[0], scope: 'global' }],
    };
    expect(() => PnlReportSummarySchema.parse(badScope)).toThrow();
  });

  it('should default export files to the four core CSVs and list acquisitions_and_transfers as optional fifth', () => {
    expect(DEFAULT_PNL_EXPORT_FILES).toEqual([
      PnlExportFile.PNL_EVENTS,
      PnlExportFile.LOT_DISPOSALS,
      PnlExportFile.SUMMARY,
      PnlExportFile.RULES_AND_SETTINGS,
    ]);
    expect(ALL_PNL_EXPORT_FILES).toEqual([
      ...DEFAULT_PNL_EXPORT_FILES,
      PnlExportFile.ACQUISITIONS_AND_TRANSFERS,
    ]);
  });
});
