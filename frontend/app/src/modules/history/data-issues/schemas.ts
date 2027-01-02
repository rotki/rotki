import type { Collection } from '@/modules/core/common/collection';
import type { PaginationRequestPayload } from '@/modules/core/common/common-types';
import { NumericString } from '@rotki/common';
import { z } from 'zod';
import { logger } from '@/modules/core/common/logging/logging';
import { HistoricalBalanceDivergenceResponse } from '@/modules/history/balances/types';
import { IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';

export const DecodingComparisonEvent = z.object({
  address: z.string().nullable().optional(),
  amount: NumericString,
  asset: z.string(),
  autoNotes: z.string().optional(),
  balanceEffect: NumericString,
  counterparty: z.string().nullable().optional(),
  customized: z.boolean(),
  eventSubtype: z.string().nullable(),
  eventType: z.string(),
  location: z.string(),
  locationLabel: z.string().nullable(),
  sequenceIndex: z.number(),
  timestamp: z.number(),
  userNotes: z.string().optional(),
});

export type DecodingComparisonEvent = z.infer<typeof DecodingComparisonEvent>;

export const TransactionDecodingComparison = z.object({
  decodedEvents: z.array(DecodingComparisonEvent),
  groupIdentifier: z.string(),
  savedEvents: z.array(DecodingComparisonEvent),
  txHash: z.string(),
});

export type TransactionDecodingComparison = z.infer<typeof TransactionDecodingComparison>;

/**
 * The stored comparisons of one attempt, skipping any that no longer parse.
 *
 * @remarks
 * These snapshots were serialised by whichever backend version wrote the attempt, so an older
 * one can be missing a field this schema requires. Failing there would reject the whole
 * `GET /data_issues` response and empty the inbox over one stale attempt, so a transaction that
 * does not parse is dropped and logged rather than thrown - the review then shows the
 * transactions that did survive. This is not a licence to paper over a schema that never matched
 * its endpoint: a comparison the current backend writes must parse.
 */
const StoredComparisons = z.array(z.unknown()).transform(stored => stored.flatMap((comparison) => {
  const parsed = TransactionDecodingComparison.safeParse(comparison);
  if (parsed.success)
    return [parsed.data];
  logger.warn('dropping a stored decoding comparison that no longer parses', parsed.error);
  return [];
}));

/**
 * A single auto-remediation attempt. The backend currently records at least the
 * strategy and its outcome; timestamps/attributions may be added later, so the
 * schema stays permissive (extra keys are preserved, rendered when present).
 */
export const AutoRemediationAttempt = z.looseObject({
  attribution: z.string().optional(),
  changedTransactionCount: z.number().optional(),
  customizedTransactionCount: z.number().optional(),
  divergence: HistoricalBalanceDivergenceResponse.optional().catch(undefined),
  outcome: z.string().optional(),
  reason: z.string().optional(),
  result: z.enum([
    'redecoding_failed',
    'redecoding_would_change_balance',
    'redecoding_would_not_change_balance',
  ]).optional(),
  strategy: z.string(),
  success: z.boolean().optional(),
  timestamp: z.number().optional(),
  toTimestamp: z.number().optional(),
  transactions: StoredComparisons.optional(),
});

export type AutoRemediationAttempt = z.infer<typeof AutoRemediationAttempt>;

const CostBasisShortfallSummary = z.object({
  eventIdentifier: z.number().nullable(),
  issueId: z.number(),
  timestamp: z.number(),
  uncoveredAmount: NumericString.nullable(),
});

export const CostBasisBalanceStop = z.object({
  appliesToFirstShortfall: z.boolean(),
  eventIdentifier: z.number(),
  groupIdentifier: z.string().nullable(),
  issueId: z.number().nullable(),
  negativeAmount: NumericString,
  timestamp: z.number(),
});

export type CostBasisBalanceStop = z.infer<typeof CostBasisBalanceStop>;

const CostBasisBalanceMismatch = z.object({
  issueId: z.number(),
  observedAt: z.number(),
});

export const MissingCostBasisContext = z.object({
  balanceMismatch: CostBasisBalanceMismatch.nullable(),
  balanceStop: CostBasisBalanceStop.nullable(),
  firstShortfall: CostBasisShortfallSummary,
  openIssuesCount: z.number(),
  rebaseReconciliation: z.object({
    adjustment: NumericString,
    eventIdentifier: z.number(),
    shortfallsCount: z.number(),
    timestamp: z.number(),
    uncoveredAmount: NumericString,
    unexplainedAmount: NumericString,
  }).optional(),
});

export type MissingCostBasisContext = z.infer<typeof MissingCostBasisContext>;

export const MissingCostBasisGroup = z.object({
  asset: z.string(),
  balanceMismatch: CostBasisBalanceMismatch.nullable(),
  balanceStop: CostBasisBalanceStop.nullable(),
  firstShortfall: CostBasisShortfallSummary,
  location: z.string(),
  locationLabel: z.string().nullable(),
  matchingIssuesCount: z.number(),
  protocol: z.string().nullable(),
});

export type MissingCostBasisGroup = z.infer<typeof MissingCostBasisGroup>;

export const MissingCostBasisSummary = z.object({
  groups: z.array(MissingCostBasisGroup),
  groupsCount: z.number(),
});

export type MissingCostBasisSummary = z.infer<typeof MissingCostBasisSummary>;

/** A report event can depend on multiple prices. The ID list is capped, the count is not. */
const MissingPriceImpact = z.object({
  affectedEventIds: z.array(z.number()),
  affectedEventsCount: z.number(),
  direct: z.boolean(),
});

/**
 * A persisted data quality issue, as served by `GET /data_issues`.
 *
 * @remarks
 * Both `kind` and `payload` stay permissive: persisted rows from earlier or other backend versions
 * can carry legacy/unrecognized `kind` strings (e.g. retired kinds like `tracked_address_transfer`).
 * Rejecting them here would fail the entire `GET /data_issues` response and empty the inbox;
 * unknown kinds fall back to humanized labels and the generic description in `transforms.ts`.
 */
export const DataIssue = z.object({
  missingCostBasisContext: MissingCostBasisContext.optional(),
  asset: z.string().nullable(),
  autoRemediationAttempts: z.array(AutoRemediationAttempt).default([]),
  createdAt: z.number(),
  eventIdentifier: z.number().nullable().default(null),
  groupIdentifier: z.string().nullable().default(null),
  id: z.number(),
  kind: z.string().min(1),
  location: z.string(),
  locationLabel: z.string().nullable(),
  missingPriceImpact: MissingPriceImpact.optional(),
  payload: z.record(z.string(), z.unknown()).default({}),
  /** Historical price source when the accounting bucket combines multiple asset identifiers. */
  priceAsset: z.string().min(1).optional(),
  protocol: z.string().nullable(),
  resolvedAt: z.number().nullable(),
  severity: z.enum(IssueSeverity),
  state: z.enum(IssueState),
  tsEnd: z.number(),
  tsStart: z.number(),
});

export type DataIssue = z.infer<typeof DataIssue>;

/**
 * `GET /data_issues` collection response. The backend only returns `entriesFound`
 * and `entriesLimit`; we derive `entriesTotal` from `entriesFound` so the shape
 * satisfies the shared `CollectionResponse`/`mapCollectionResponse` contract.
 */
export const DataIssuesCollectionResponse = z
  .object({
    entries: z.array(DataIssue),
    missingCostBasisSummary: MissingCostBasisSummary.optional(),
    entriesFound: z.number(),
    entriesLimit: z.number().default(-1),
    numUnpricedEvents: z.number().optional(),
  })
  .transform(response => ({ ...response, entriesTotal: response.entriesFound }));

export type DataIssuesCollectionResponse = z.infer<typeof DataIssuesCollectionResponse>;

export type DataIssuesCollection = Collection<DataIssue> & Pick<DataIssuesCollectionResponse, 'missingCostBasisSummary' | 'numUnpricedEvents'>;

/**
 * Request payload for listing data issues.
 *
 * @remarks
 * Field names map 1:1 to the backend query params after snake_case transformation, so
 * `locationLabel` becomes `location_label`. `state` and `kind` are multi-valued.
 */
export interface DataIssuesRequestPayload extends PaginationRequestPayload<DataIssue> {
  readonly state?: string | string[];
  readonly kind?: string | string[];
  readonly location?: string;
  readonly locationLabel?: string;
  readonly asset?: string;
  readonly fromTimestamp?: number;
  readonly toTimestamp?: number;
  readonly manualOnly?: boolean;
  readonly pnlEventFilters?: string;
  readonly pnlReportScope?: boolean;
  readonly pnlFromTimestamp?: number;
  readonly pnlToTimestamp?: number;
}

export const InvalidEventAmountPayload = z.object({
  amount: NumericString,
  eventIdentifier: z.number(),
});

export type InvalidEventAmountPayload = z.infer<typeof InvalidEventAmountPayload>;

export const NegativeBalancePayload = z.object({
  derivedBalanceBeforeEvent: NumericString,
  eventIdentifier: z.number(),
  inMemoryNegativeAmount: NumericString,
  reason: z.string().optional(),
});

export type NegativeBalancePayload = z.infer<typeof NegativeBalancePayload>;

export const RebasingTokenPayload = z.object({
  blockNumber: z.number().nullable(),
  eventIdentifier: z.number(),
  reason: z.enum([
    'archive_node_unavailable',
    'historical_balance_query_failed',
    'missing_transaction',
    'unsupported_bucket',
  ]),
});

export type RebasingTokenPayload = z.infer<typeof RebasingTokenPayload>;

export const CurrentBalanceMismatchPayload = z.object({
  accruedInterest: NumericString.nullable().optional(),
  delta: NumericString,
  derivedBalance: NumericString,
  latestEventIdentifier: z.number().nullable(),
  observedBalance: NumericString,
  queriedAtTs: z.number(),
});

export type CurrentBalanceMismatchPayload = z.infer<typeof CurrentBalanceMismatchPayload>;

export const UnmatchedBridgePayload = z.object({
  bridge: z.record(z.string(), z.unknown()).optional(),
  counterparty: z.string().optional(),
  direction: z.enum(['deposit', 'withdrawal']),
  eventIdentifier: z.number(),
  groupIdentifier: z.string(),
});

export type UnmatchedBridgePayload = z.infer<typeof UnmatchedBridgePayload>;

export const MissingPricePayload = z.object({
  amount: NumericString,
  direction: z.enum(['receive', 'spend', 'fee', 'swap']),
  eventIdentifier: z.number(),
  groupIdentifier: z.string(),
  toAsset: z.string(),
});

export type MissingPricePayload = z.infer<typeof MissingPricePayload>;

export const MissingCostBasisPayload = z.object({
  coveredAmount: NumericString,
  eventIdentifier: z.number(),
  fallbackBasis: z.string(),
  groupIdentifier: z.string(),
  requestedAmount: NumericString,
  uncoveredAmount: NumericString,
});

export type MissingCostBasisPayload = z.infer<typeof MissingCostBasisPayload>;

const IncompleteSwapLeg = z.object({
  amount: NumericString,
  asset: z.string(),
  eventIdentifier: z.number(),
  subtype: z.string(),
});

export const IncompleteSwapPayload = z.object({
  eventIdentifier: z.number(),
  eventIdentifiers: z.array(z.number()),
  excludedAssets: z.array(z.string()).default([]),
  groupIdentifier: z.string(),
  missingOrExcludedReason: z.enum(['ignored_asset', 'ignored_action', 'missing_counterpart_leg']),
  presentLegs: z.array(IncompleteSwapLeg).default([]),
});

export type IncompleteSwapPayload = z.infer<typeof IncompleteSwapPayload>;

export const UnmatchedExchangeTransferPayload = z.object({
  address: z.string().nullable().optional(),
  amount: NumericString,
  eventIdentifier: z.number(),
  groupIdentifier: z.string(),
  subtype: z.enum(['spend', 'receive']),
  txRef: z.string().nullable().optional(),
});

export type UnmatchedExchangeTransferPayload = z.infer<typeof UnmatchedExchangeTransferPayload>;

/** Manual confirmation metadata persisted in `issue.payload.resolution`. */
export const IssueResolution = z.object({
  disposition: z.string().optional(),
  manual: z.boolean().optional(),
  note: z.string().optional(),
});

export type IssueResolution = z.infer<typeof IssueResolution>;

/** Known `status` values returned by `GET /data_issues/diagnostics/health`. */
export const AccountingHealthStatus = {
  BLOCKED: 'blocked',
  DISABLED: 'disabled',
  HEALTHY: 'healthy',
  MISMATCH: 'mismatch',
  OBSERVED_ONLY_MISMATCH: 'observed_only_mismatch',
  PROCESSING_PENDING: 'processing_pending',
  UNPROCESSED: 'unprocessed',
  UNVERIFIED: 'unverified',
} as const;

export type AccountingHealthStatus = typeof AccountingHealthStatus[keyof typeof AccountingHealthStatus];

/** Freshness of the derived historical balances in `GET /data_issues/diagnostics/health`. */
const AccountingHealthProcessing = z.object({
  active: z.boolean().optional(),
  costBasisPending: z.boolean().optional(),
  costBasisStalledReason: z.string().nullish(),
  hasUnprocessedEvents: z.boolean(),
  lastProcessingTsS: z.number().nullable(),
  staleFromTsMs: z.number().nullable(),
});

/** Pending EVM transaction decoding counts in `GET /data_issues/diagnostics/health`. */
const AccountingHealthPendingDecoding = z.object({
  total: z.number(),
});

/**
 * Subset of `GET /data_issues/diagnostics/health` needed to know whether history processing has
 * completed and is current before affirming that zero issues means healthy data.
 */
export const AccountingHealth = z.object({
  featureEnabled: z.boolean(),
  issues: z.object({
    counts: z.array(z.object({ count: z.number(), state: z.string() })),
    openTotal: z.number(),
  }).optional(),
  pendingDecoding: AccountingHealthPendingDecoding.optional(),
  processing: AccountingHealthProcessing.optional(),
  status: z.string().min(1),
});

export type AccountingHealth = z.infer<typeof AccountingHealth>;
