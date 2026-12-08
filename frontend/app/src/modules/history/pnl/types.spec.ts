import { describe, expect, it } from 'vitest';
import {
  PnlEventCategory,
  PnlReportSummarySchema,
  PnlRuleScope,
} from '@/modules/history/pnl/types';
import { AccountingTreatment } from '@/modules/settings/types/accounting';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

const baseRawSummary = {
  appliedRules: [
    {
      accountingTreatment: AccountingTreatment.SWAP,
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
    rules_and_settings: 19,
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
    largestLoss: null,
    netFeePnl: '-12.34',
    topGainer: { asset: 'ETH', totalPnl: '500.5' },
  },
  method: CostBasisMethod.FIFO,
  profitCurrency: 'USD',
  rulesAttributionComplete: true,
  settings: {
    costBasisMethod: CostBasisMethod.FIFO,
    ethStakingTaxableAfterWithdrawalEnabled: false,
    includeCrypto2crypto: true,
    includeFeesInCostBasis: true,
    includeGasCosts: true,
    mainCurrency: 'USD',
    negativeBalanceDustThreshold: '0.00001',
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
    expect(parsed.insights.netFeePnl.toString()).toBe('-12.34');
    expect(parsed.rulesAttributionComplete).toBe(true);
    expect(parsed.settings.negativeBalanceDustThreshold.toString()).toBe('0.00001');
    expect(parsed.health.openDataIssues.byKind).toEqual({ negative_balance: 1, unmatched_bridge: 2 });
    expect(parsed.exportCounts.acquisitions_and_transfers).toBe(8);
  });

  it('should reject an unknown cost basis method, rule scope, or accounting treatment', () => {
    const badMethod = { ...baseRawSummary, method: 'unknown' };
    expect(() => PnlReportSummarySchema.parse(badMethod)).toThrow();

    const badScope = {
      ...baseRawSummary,
      appliedRules: [{ ...baseRawSummary.appliedRules[0], scope: 'global' }],
    };
    expect(() => PnlReportSummarySchema.parse(badScope)).toThrow();

    const badTreatment = {
      ...baseRawSummary,
      appliedRules: [{ ...baseRawSummary.appliedRules[0], accountingTreatment: 'invalid_treatment' }],
    };
    expect(() => PnlReportSummarySchema.parse(badTreatment)).toThrow();
  });
});
