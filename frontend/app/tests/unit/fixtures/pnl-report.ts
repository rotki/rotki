import { BigNumber, Zero } from '@rotki/common';
import {
  type PnlAppliedRule,
  type PnlBreakdownRow,
  type PnlCostBasisSettings,
  type PnlReportSummary,
  PnlRuleScope,
  type PnlTotals,
  type PnlUnruledEvent,
  type PnlUnruledEventGroup,
} from '@/modules/history/pnl/types';
import {
  CostBasisMethod,
  LiquidityPoolProfitCalculationMethod,
} from '@/modules/settings/types/user-settings';

export function makePnlBreakdownRow(overrides: Partial<PnlBreakdownRow> & { key: string }): PnlBreakdownRow {
  const realizedPnl = overrides.realizedPnl ?? Zero;
  const taxfreePnl = overrides.taxfreePnl ?? Zero;
  return {
    basisRemoved: Zero,
    numEvents: 1,
    numUnpricedEvents: 0,
    proceeds: Zero,
    realizedPnl,
    taxfreePnl,
    totalPnl: overrides.totalPnl ?? realizedPnl.plus(taxfreePnl),
    ...overrides,
  };
}

export function makePnlTotals(overrides: Partial<PnlTotals> = {}): PnlTotals {
  return {
    basisRemoved: BigNumber('100'),
    disposalsTaxablePnl: BigNumber('50'),
    feesTaxablePnl: Zero,
    incomeTaxablePnl: Zero,
    lotsConsumedCount: 1,
    numEvents: 2,
    numUnpricedEvents: 0,
    proceeds: BigNumber('150'),
    taxablePnl: BigNumber('50'),
    taxfreeLotsCount: 0,
    taxfreePnl: Zero,
    totalPnl: BigNumber('50'),
    ...overrides,
  };
}

export function makePnlSettings(overrides: Partial<PnlCostBasisSettings> = {}): PnlCostBasisSettings {
  return {
    costBasisMethod: CostBasisMethod.FIFO,
    ethStakingTaxableAfterWithdrawalEnabled: false,
    includeCrypto2crypto: true,
    includeFeesInCostBasis: true,
    includeGasCosts: true,
    lpProfitCalculationMethod: LiquidityPoolProfitCalculationMethod.VALUE,
    mainCurrency: 'USD',
    negativeBalanceDustThreshold: BigNumber('0.0001'),
    taxfreeAfterPeriod: null,
    treatEth2AsEth: false,
    walletBasedCostTracking: false,
    ...overrides,
  };
}

export function makePnlAppliedRule(overrides: Partial<PnlAppliedRule> & { identifier: number }): PnlAppliedRule {
  return {
    accountingTreatment: null,
    countCostBasisPnl: true,
    countEntireAmountSpend: false,
    counterparty: null,
    eventIds: null,
    eventSubtype: 'spend',
    eventType: 'trade',
    matchedEvents: 1,
    pnlImpact: Zero,
    scope: PnlRuleScope.DEFAULT,
    taxable: true,
    ...overrides,
  };
}

export function makePnlUnruledEvent(overrides: Partial<PnlUnruledEvent> & { eventIdentifier: number }): PnlUnruledEvent {
  return {
    amount: BigNumber('0.775'),
    asset: 'ETH',
    location: 'ethereum',
    timestamp: Date.UTC(2022, 4, 17),
    ...overrides,
  };
}

export function makePnlUnruledEventGroup(overrides: Partial<PnlUnruledEventGroup> = {}): PnlUnruledEventGroup {
  const events = overrides.events ?? [makePnlUnruledEvent({ eventIdentifier: 1 })];
  return {
    counterparty: null,
    count: overrides.count ?? events.length,
    events,
    eventSubtype: 'reward',
    eventType: 'receive',
    ...overrides,
  };
}

export function makePnlSummary(overrides: Partial<PnlReportSummary> = {}): PnlReportSummary {
  return {
    appliedRules: [],
    breakdowns: { byAsset: [], byCategory: [], byLocation: [], byMonth: [] },
    exportCounts: {
      acquisitions_and_transfers: 2,
      lot_disposals: 2,
      pnl_events: 2,
      rules_and_settings: 10,
      summary: 5,
    },
    health: {
      openDataIssues: { byKind: {}, total: 0 },
      stale: false,
      unprocessedFromTs: null,
    },
    insights: { largestLoss: null, netFeePnl: Zero, topGainer: null },
    method: CostBasisMethod.FIFO,
    profitCurrency: 'USD',
    rulesAttributionComplete: true,
    settings: makePnlSettings(),
    totals: makePnlTotals(),
    unruledEventGroups: [],
    unruledEventsCount: 0,
    ...overrides,
  };
}
