import { z } from 'zod';
import { KusamaRecord, PaymentRecord } from './annual-imports';

export const AnnualPolicy = z.enum(['cost', 'lower_of_cost', 'annual_reset']);

export const SamePoolSwap = z.enum(['carry', 'market']);

export const Treatment = z.enum(['income', 'expense', 'payment', 'neutral', 'exclude', 'grant', 'donation', 'invoiced']);

export const OverrideTreatment = z.enum([...Treatment.options, 'receipt_units']);

const Position = z.object({
  address: z.string(),
  amount: z.string(),
  asset: z.string(),
  location: z.string(),
  pool: z.string().optional(),
  protocol: z.string().optional(),
  receiptAmount: z.string().optional(),
  receiptAsset: z.string().optional(),
});

const Custody = z.object({
  asset: z.string().optional(),
  location: z.string().optional(),
  locationLabel: z.string().nullish(),
  protocol: z.string().nullish(),
});

const JournalEntry = Position.extend({
  basis: z.string(),
  canOverride: z.boolean().optional(),
  canPrice: z.boolean().optional(),
  category: z.string(),
  destination: Custody.nullish(),
  matchedRef: z.string().optional(),
  nativeAsset: z.string().optional(),
  notes: z.string(),
  originalCategory: z.string().optional(),
  pnl: z.string(),
  price: z.string().nullable(),
  priceAsset: z.string().optional(),
  priceSource: z.string().optional(),
  proceeds: z.string(),
  reason: z.string().optional(),
  receiptDelta: z.string().optional(),
  receiptProtocol: z.string().optional(),
  receiptUnderlying: z.string().optional(),
  ref: z.string(),
  source: Custody.nullish(),
  timestamp: z.int(),
  treatment: z.string().optional(),
  wrappedAmount: z.string().nullish(),
  wrappedAsset: z.string().optional(),
});

const Pool = z.object({
  amount: z.string(),
  asset: z.string(),
  avgCost: z.string(),
  canPrice: z.boolean().optional(),
  carry: z.string(),
  cost: z.string(),
  depreciated: z.boolean(),
  loss: z.string(),
  originalAvgCost: z.string(),
  outstanding: z.string().optional(),
  price: z.string().nullable(),
  priceSource: z.string().optional(),
  reversal: z.string(),
});

const Settlement = z.object({
  allocatedEur: z.string().optional(),
  amount: z.string(),
  bookedEur: z.string(),
  currency: z.string(),
  date: z.string(),
  feeBooked: z.boolean(),
  invoice: z.string(),
  ref: z.string(),
  reviewReason: z.string().optional(),
});

const PositionChange = Position.pick({ address: true, asset: true, location: true, pool: true, protocol: true }).required().extend({
  afterAmount: z.string().optional(),
  afterArrivalTimestamp: z.coerce.number().int().optional(),
  afterReceiptAmount: z.string().optional(),
  afterReceiptAsset: z.string().optional(),
  beforeAmount: z.string().optional(),
  beforeArrivalTimestamp: z.coerce.number().int().optional(),
  beforeReceiptAmount: z.string().optional(),
  beforeReceiptAsset: z.string().optional(),
});

const Change = z.object({
  change: z.enum(['added', 'removed', 'updated']),
  name: z.string(),
});

const PoolChange = Change.extend({
  amount: z.string(),
  carry: z.string(),
  kind: z.literal('asset'),
  outstanding: z.string(),
});

const OpeningChanges = z.object({
  carry: z.string(),
  changedPools: z.int().nonnegative(),
  changedPositions: z.int().nonnegative(),
  changes: z.array(PoolChange),
  mappings: z.array(z.object({ after: z.string(), asset: z.string(), before: z.string() })).optional(),
  positions: z.array(PositionChange),
  revisionId: z.int().positive(),
});

const Comparison = OpeningChanges.pick({ changedPools: true, mappings: true, revisionId: true }).extend({
  changedCategories: z.int().nonnegative(),
  changedPositions: z.int().nonnegative().optional(),
  changes: z.array(z.discriminatedUnion('kind', [
    PoolChange.extend({
      acquiredAmount: z.string().optional(),
      acquiredCost: z.string().optional(),
      afterPrice: z.string().optional(),
      afterPriceSource: z.string().optional(),
      beforePrice: z.string().optional(),
      beforePriceSource: z.string().optional(),
      cost: z.string(),
      disposedAmount: z.string().optional(),
      disposedCost: z.string().optional(),
      eventPnl: z.string().optional(),
      loss: z.string(),
      openingAmount: z.string().optional(),
      openingCost: z.string().optional(),
      reversal: z.string(),
    }),
    Change.extend({ kind: z.literal('category'), pnl: z.string() }),
  ])).optional(),
  firstChange: z.string().nullable(),
  firstEvidenceChange: z.string().optional(),
  positions: z.array(PositionChange).optional(),
  settlements: z.array(z.object({
    afterAmount: z.string().optional(),
    afterAllocatedEur: z.string().optional(),
    afterBookedEur: z.string().optional(),
    afterCurrency: z.string().optional(),
    afterDate: z.string().optional(),
    afterDifference: z.string().nullish(),
    afterFeeBooked: z.boolean().optional(),
    afterInvoice: z.string().optional(),
    afterReviewReason: z.string().optional(),
    afterSettlementEur: z.string().nullish(),
    beforeAmount: z.string().optional(),
    beforeAllocatedEur: z.string().optional(),
    beforeBookedEur: z.string().optional(),
    beforeCurrency: z.string().optional(),
    beforeDate: z.string().optional(),
    beforeDifference: z.string().nullish(),
    beforeFeeBooked: z.boolean().optional(),
    beforeInvoice: z.string().optional(),
    beforeReviewReason: z.string().optional(),
    beforeSettlementEur: z.string().nullish(),
    ref: z.string(),
  })).optional(),
  totalPnl: z.string(),
});

const Report = z.object({
  approvedBaselineId: z.int().positive().nullish(),
  categories: z.array(z.object({ category: z.string(), pnl: z.string() })),
  comparison: Comparison.nullish(),
  effectiveMappings: z.array(z.object({ asset: z.string(), pool: z.string() })).optional(),
  eventPnl: z.string(),
  issues: z.array(z.object({
    blocking: z.boolean(),
    message: z.string(),
    ref: z.string(),
    valueEur: z.string().nullish(),
  })),
  journal: z.array(JournalEntry),
  loss: z.string(),
  openingChanges: OpeningChanges.nullish(),
  pools: z.array(Pool),
  positions: z.array(Position),
  reversal: z.string(),
  settlements: z.array(Settlement.extend({
    difference: z.string().nullable(),
    settlementEur: z.string().nullable(),
  })).default([]),
  totalPnl: z.string(),
});

/** Keep the original decimal strings, CSV text and any additional calculation inputs for a rerun. */
export const AnnualInputsSchema = z.looseObject({
  adjustmentsCsv: z.string().optional(),
  allowOpeningRounding: z.boolean().optional(),
  compareTo: z.int().positive().optional(),
  costsCsv: z.string().nullish(),
  kusama: z.array(KusamaRecord).optional(),
  mappings: z.array(z.looseObject({ asset: z.string(), pool: z.string() })).optional(),
  notes: z.string().optional(),
  openingChangeReason: z.string().optional(),
  overrides: z.array(z.looseObject({ reason: z.string(), ref: z.string(), treatment: OverrideTreatment })).optional(),
  overridesCsv: z.string().optional(),
  parentId: z.int().nullish(),
  payments: z.array(PaymentRecord).optional(),
  policy: AnnualPolicy.optional(),
  poolCustody: z.boolean().optional(),
  positionsCsv: z.string().nullish(),
  prices: z.array(z.looseObject({ asset: z.string(), price: z.string(), reason: z.string(), timestamp: z.int() })).optional(),
  pricesCsv: z.string().optional(),
  principalProtocols: z.array(z.string()).optional(),
  rules: z.array(z.looseObject({ category: z.string(), contains: z.string(), reason: z.string(), treatment: Treatment })).optional(),
  samePoolSwap: SamePoolSwap.optional(),
  settlements: z.array(Settlement.loose()).optional(),
  threshold: z.string().optional(),
  year: z.int().min(1970).max(2099),
});

export function validAnnualYear(value: string): boolean {
  return /^\d{4}$/.test(value) && AnnualInputsSchema.shape.year.safeParse(Number(value)).success;
}

export const AnnualSummarySchema = z.object({
  approved: z.boolean(),
  createdAt: z.int(),
  identifier: z.int(),
  issueCount: z.int().nonnegative(),
  parentId: z.int().nullable(),
  policy: AnnualPolicy,
  totalPnl: z.string(),
  year: z.int(),
});

export const AnnualDetailSchema = AnnualSummarySchema.extend({
  inputs: AnnualInputsSchema,
  report: Report,
});

export type AnnualInputs = z.infer<typeof AnnualInputsSchema>;

export type AnnualSummary = z.infer<typeof AnnualSummarySchema>;

export type AnnualDetail = z.infer<typeof AnnualDetailSchema>;

export type AnnualReport = z.infer<typeof Report>;

export type AnnualComparison = z.infer<typeof Comparison>;

export type AnnualChanges = AnnualComparison | z.infer<typeof OpeningChanges>;

export type ComparisonSection = 'categories' | 'pools' | 'positions';

export type Adjustment = { ref: string } | { asset: string; timestamp: number };
