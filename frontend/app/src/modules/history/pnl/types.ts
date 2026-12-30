import type { PnlEventFilters } from '@/modules/history/pnl/pnl-filters';
import { NumericString } from '@rotki/common';
import { z } from 'zod';
import { HoldingTerm } from '@/modules/history/cost-basis/holding-term';
import { AccountingTreatment } from '@/modules/settings/types/accounting';
import {
  CostBasisMethod,
  HoldingPeriodUnit,
  LiquidityPoolProfitCalculationMethod,
  LiquidityPoolProfitCalculationMethodEnum,
} from '@/modules/settings/types/user-settings';

export const PnlEventCategory = {
  DISPOSAL: 'disposal',
  FEE: 'fee',
  INCOME: 'income',
  STAKING_REWARD: 'staking_reward',
} as const;

export type PnlEventCategory = typeof PnlEventCategory[keyof typeof PnlEventCategory];

export const PnlRuleScope = {
  DEFAULT: 'default',
  EVENT_OVERRIDE: 'event_override',
  PROTOCOL: 'protocol',
} as const;

export type PnlRuleScope = typeof PnlRuleScope[keyof typeof PnlRuleScope];

export const PnlExportFile = {
  ACQUISITIONS_AND_TRANSFERS: 'acquisitions_and_transfers',
  LOT_DISPOSALS: 'lot_disposals',
  PNL_EVENTS: 'pnl_events',
  RULES_AND_SETTINGS: 'rules_and_settings',
  SUMMARY: 'summary',
} as const;

export type PnlExportFile = typeof PnlExportFile[keyof typeof PnlExportFile];

export const DEFAULT_PNL_EXPORT_FILES: readonly PnlExportFile[] = [
  PnlExportFile.PNL_EVENTS,
  PnlExportFile.LOT_DISPOSALS,
  PnlExportFile.SUMMARY,
  PnlExportFile.RULES_AND_SETTINGS,
] as const;

export const ALL_PNL_EXPORT_FILES: readonly PnlExportFile[] = [
  ...DEFAULT_PNL_EXPORT_FILES,
  PnlExportFile.ACQUISITIONS_AND_TRANSFERS,
] as const;

const CostBasisMethodSchema = z.enum(CostBasisMethod);
const PnlRuleScopeSchema = z.enum(PnlRuleScope);
const AccountingTreatmentSchema = z.enum(AccountingTreatment);

const PnlTotalsSchema = z.object({
  basisRemoved: NumericString,
  disposalsTaxablePnl: NumericString,
  feesTaxablePnl: NumericString,
  incomeTaxablePnl: NumericString,
  lotsConsumedCount: z.number(),
  numEvents: z.number(),
  numUnpricedEvents: z.number(),
  proceeds: NumericString,
  superficialLoss: NumericString.optional(),
  taxablePnl: NumericString,
  taxfreeLotsCount: z.number(),
  taxfreePnl: NumericString,
  totalPnl: NumericString,
});

export type PnlTotals = z.infer<typeof PnlTotalsSchema>;

const PnlAssetHighlightSchema = z.object({
  asset: z.string(),
  totalPnl: NumericString,
});

const PnlInsightsSchema = z.object({
  largestLoss: PnlAssetHighlightSchema.nullable(),
  netFeePnl: NumericString,
  topGainer: PnlAssetHighlightSchema.nullable(),
});

export type PnlInsights = z.infer<typeof PnlInsightsSchema>;

const PnlBreakdownRowSchema = z.object({
  basisRemoved: NumericString,
  key: z.string(),
  numEvents: z.number(),
  numUnpricedEvents: z.number(),
  proceeds: NumericString,
  realizedPnl: NumericString,
  superficialLoss: NumericString.optional(),
  taxfreePnl: NumericString,
  totalPnl: NumericString,
});

export type PnlBreakdownRow = z.infer<typeof PnlBreakdownRowSchema>;

const PnlAccountAssetSchema = z.object({
  amountDisposed: NumericString,
  asset: z.string(),
  basisRemoved: NumericString,
  eventAsset: z.string().nullable(),
  eventLocationLabel: z.string().nullable(),
  proceeds: NumericString,
  totalPnl: NumericString,
  unpriced: z.boolean(),
});

const PnlAccountSchema = PnlBreakdownRowSchema.extend({
  assets: z.array(PnlAccountAssetSchema),
  location: z.string(),
  locationLabel: z.string().nullable(),
});

export type PnlAccount = z.infer<typeof PnlAccountSchema>;

const PnlBreakdownsSchema = z.object({
  byAccount: z.array(PnlAccountSchema).optional(),
  byAsset: z.array(PnlBreakdownRowSchema),
  byCategory: z.array(PnlBreakdownRowSchema),
  byHoldingPeriod: z.array(PnlBreakdownRowSchema.extend({ key: HoldingTerm })).optional(),
  byLocation: z.array(PnlBreakdownRowSchema),
  byMonth: z.array(PnlBreakdownRowSchema),
});

export type PnlBreakdowns = z.infer<typeof PnlBreakdownsSchema>;

/** Snapshot of all `COST_BASIS_SETTINGS` used to materialize cost basis. */
const PnlCostBasisSettingsSchema = z.object({
  costBasisMethod: CostBasisMethodSchema,
  ethStakingTaxableAfterWithdrawalEnabled: z.boolean(),
  holdingPeriodEnabled: z.boolean().optional(),
  holdingPeriodLength: z.number().optional(),
  holdingPeriodUnit: HoldingPeriodUnit.optional(),
  includeCrypto2crypto: z.boolean(),
  includeFeesInCostBasis: z.boolean(),
  includeGasCosts: z.boolean(),
  lpProfitCalculationMethod: LiquidityPoolProfitCalculationMethodEnum.default(LiquidityPoolProfitCalculationMethod.VALUE),
  mainCurrency: z.string(),
  negativeBalanceDustThreshold: NumericString,
  /** Holding threshold in seconds, or null when tax-free holding period is disabled. */
  taxfreeAfterPeriod: z.number().nullable(),
  treatEth2AsEth: z.boolean(),
  walletBasedCostTracking: z.boolean().default(false),
});

export type PnlCostBasisSettings = z.infer<typeof PnlCostBasisSettingsSchema>;

const PnlAppliedRuleSchema = z.object({
  accountingTreatment: AccountingTreatmentSchema.nullable(),
  countCostBasisPnl: z.boolean(),
  countEntireAmountSpend: z.boolean(),
  counterparty: z.string().nullable(),
  eventIds: z.array(z.number()).nullable(),
  eventSubtype: z.string(),
  eventType: z.string(),
  identifier: z.number(),
  matchedEvents: z.number(),
  pnlImpact: NumericString,
  scope: PnlRuleScopeSchema,
  taxable: z.boolean(),
});

export type PnlAppliedRule = z.infer<typeof PnlAppliedRuleSchema>;

const PnlUnruledEventSchema = z.object({
  amount: NumericString,
  asset: z.string(),
  eventIdentifier: z.number(),
  location: z.string(),
  /** History event time in milliseconds. */
  timestamp: z.number(),
});

export type PnlUnruledEvent = z.infer<typeof PnlUnruledEventSchema>;

const PnlUnruledEventGroupSchema = z.object({
  counterparty: z.string().nullable(),
  count: z.number(),
  defaultRuleCount: z.number().optional(),
  events: z.array(PnlUnruledEventSchema),
  eventSubtype: z.string(),
  eventType: z.string(),
});

export type PnlUnruledEventGroup = z.infer<typeof PnlUnruledEventGroupSchema>;

const PnlOpenDataIssuesSchema = z.object({
  byKind: z.record(z.string(), z.number()),
  total: z.number(),
});

const PnlHealthSchema = z.object({
  openDataIssues: PnlOpenDataIssuesSchema,
  stale: z.boolean(),
  /** Timestamp in milliseconds from which cost basis needs reprocessing, or null when current. */
  unprocessedFromTs: z.number().nullable(),
});

export type PnlHealth = z.infer<typeof PnlHealthSchema>;

const PnlExportCountsSchema = z.object({
  [PnlExportFile.PNL_EVENTS]: z.number(),
  [PnlExportFile.LOT_DISPOSALS]: z.number(),
  [PnlExportFile.SUMMARY]: z.number(),
  [PnlExportFile.RULES_AND_SETTINGS]: z.number(),
  [PnlExportFile.ACQUISITIONS_AND_TRANSFERS]: z.number(),
});

export type PnlExportCounts = z.infer<typeof PnlExportCountsSchema>;

export const PnlReportSummarySchema = z.object({
  appliedRules: z.array(PnlAppliedRuleSchema),
  breakdowns: PnlBreakdownsSchema,
  exportCounts: PnlExportCountsSchema,
  health: PnlHealthSchema,
  insights: PnlInsightsSchema,
  method: CostBasisMethodSchema,
  profitCurrency: z.string(),
  rulesAttributionComplete: z.boolean(),
  settings: PnlCostBasisSettingsSchema,
  spending: z.object({
    assets: z.array(z.object({ amount: NumericString, asset: z.string() })),
    priced: z.number(),
    unpriced: z.number(),
    value: NumericString,
  }).optional(),
  totals: PnlTotalsSchema,
  unruledEventGroups: z.array(PnlUnruledEventGroupSchema).default([]),
  unruledEventsCount: z.number(),
});

export type PnlReportSummary = z.infer<typeof PnlReportSummarySchema>;

export interface PnlSummaryFilter extends PnlEventFilters {
  /** Period start in Unix seconds (inclusive). Omit for all-time start. */
  fromTimestamp?: number;
  /** Period end in Unix seconds (inclusive). Omit for all-time end. */
  toTimestamp?: number;
}

export const PnlExportDirectoryResponseSchema = z.object({
  files: z.array(z.string()),
});

export type PnlExportDirectoryResponse = z.infer<typeof PnlExportDirectoryResponseSchema>;

export interface PnlExportDownloadRequest extends PnlSummaryFilter {
  files: PnlExportFile[];
}

export interface PnlExportDirectoryRequest extends PnlExportDownloadRequest {
  directoryPath: string;
}
