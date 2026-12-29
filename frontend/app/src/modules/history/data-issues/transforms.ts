import type { BigNumber } from '@rotki/common';
import type { LocationQueryRaw, RouteLocationRaw } from 'vue-router';
import type {
  IssueDescription,
  RemediationTimelineItem,
} from '@/modules/history/data-issues/types';
import { fromNullable, getOr } from 'plainfp/option';
import { pipe } from 'plainfp/pipe';
import { type MessageKey, msg } from '@/message-key';
import { isKnownIssueKind, IssueKind } from '@/modules/history/data-issues/constants';
import {
  describeIncompleteSwap,
  describeMissingCostBasis,
  describeMissingPrice,
  describeUnmatchedExchangeTransfer,
} from '@/modules/history/data-issues/pnl-transforms';
import {
  type AutoRemediationAttempt,
  CurrentBalanceMismatchPayload,
  type DataIssue,
  InvalidEventAmountPayload,
  NegativeBalancePayload,
  RebasingTokenPayload,
  UnmatchedBridgePayload,
} from '@/modules/history/data-issues/schemas';

/**
 * Highest decimal count rendered verbatim before falling back to the user's floating precision.
 *
 * @remarks
 * Standard EVM tokens have at most 18 decimals; ray-divided accrued interest and interest-adjusted
 * deltas carry up to ~78 decimals from backend arithmetic, which would overflow summary tiles and
 * bloat description tooltips.
 */
export const MAX_EXACT_DECIMALS = 18;

/**
 * Exact decimal count for a token amount, or `undefined` when it exceeds {@link MAX_EXACT_DECIMALS}
 * so the display formatter falls back to user precision while keeping the full value in its tooltip.
 */
export function exactDecimals(amount: BigNumber): number | undefined {
  const decimals = amount.decimalPlaces();
  if (decimals === null || decimals > MAX_EXACT_DECIMALS)
    return undefined;
  return decimals;
}

/** Whether an accrued-interest adjustment is non-zero and should be surfaced to the user. */
export function hasAccruedInterest(amount: BigNumber | null | undefined): amount is BigNumber {
  return Boolean(amount && !amount.isZero());
}

/**
 * Turns a raw strategy identifier (e.g. `reprocess_event`) into a human label
 * (`Reprocess event`).
 */
export function humanizeStrategy(strategy: string): string {
  const normalized = strategy.replaceAll(/[_-]+/g, ' ').trim();
  if (normalized.length === 0)
    return strategy;
  return normalized.charAt(0).toUpperCase() + normalized.slice(1);
}

/**
 * The translated label for a strategy, for the few that have one.
 *
 * @remarks
 * Returns a key rather than a translation so the label resolves in the component, through its own
 * `t`, and follows a locale change. Strategies with no entry fall back to
 * {@link humanizeStrategy}.
 */
export function strategyMessageKey(strategy: string): MessageKey | undefined {
  if (strategy === 'balance_divergence')
    return msg.$t('data_issues.detail.checked_balances');
  return strategy === 'redecode_customized_transactions'
    ? msg.$t('data_issues.detail.checked_customizations')
    : undefined;
}

/**
 * Describes what is wrong with an issue, narrowed by its `kind`. Returns the i18n
 * keypath and its interpolation values (the asset as an identifier, the numbers as
 * `BigNumber`s) so the display can render the asset as a resolved symbol and the
 * amounts with the user's decimals setting, rather than baking raw values into a
 * string. Also exposes an optional `eventIdentifier` to deep-link the offending event.
 */
function describeNegativeBalance(issue: DataIssue): IssueDescription | undefined {
  const parsed = NegativeBalancePayload.safeParse(issue.payload);
  if (!parsed.success)
    return undefined;
  const payload = parsed.data;
  return {
    amounts: {
      amount: payload.inMemoryNegativeAmount,
      before: payload.derivedBalanceBeforeEvent,
    },
    asset: issue.asset ?? undefined,
    eventIdentifier: payload.eventIdentifier,
    messageKey: payload.reason === 'untracked_exchange'
      ? msg.$t('data_issues.description.negative_balance_untracked_exchange')
      : msg.$t('data_issues.description.negative_balance'),
    shortMessageKey: payload.reason === 'untracked_exchange'
      ? msg.$t('data_issues.description_short.negative_balance_untracked_exchange')
      : msg.$t('data_issues.description_short.negative_balance'),
  };
}

function describeBalanceMismatch(issue: DataIssue): IssueDescription | undefined {
  const parsed = CurrentBalanceMismatchPayload.safeParse(issue.payload);
  if (!parsed.success)
    return undefined;
  const payload = parsed.data;
  const accruedInterest = hasAccruedInterest(payload.accruedInterest)
    ? payload.accruedInterest
    : undefined;
  return {
    amounts: {
      ...(accruedInterest ? { accruedInterest } : {}),
      delta: payload.delta,
      derived: payload.derivedBalance,
      observed: payload.observedBalance,
    },
    asset: issue.asset ?? undefined,
    eventIdentifier: pipe(
      fromNullable(payload.latestEventIdentifier),
      (option): number | undefined => getOr(option, undefined),
    ),
    messageKey: accruedInterest
      ? msg.$t('data_issues.description.current_balance_mismatch_with_interest')
      : msg.$t('data_issues.description.current_balance_mismatch'),
    shortMessageKey: msg.$t('data_issues.description_short.current_balance_mismatch'),
  };
}

function describeRebasingToken(issue: DataIssue): IssueDescription | undefined {
  const parsed = RebasingTokenPayload.safeParse(issue.payload);
  if (!parsed.success)
    return undefined;

  const description = {
    amounts: {},
    asset: issue.asset ?? undefined,
    eventIdentifier: parsed.data.eventIdentifier,
  };

  switch (parsed.data.reason) {
    case 'archive_node_unavailable':
      return {
        ...description,
        messageKey: msg.$t('data_issues.description.rebasing_token_archive_node_unavailable'),
        shortMessageKey: msg.$t('data_issues.description_short.rebasing_token_archive_node_unavailable'),
      };
    case 'historical_balance_query_failed':
      return {
        ...description,
        messageKey: msg.$t('data_issues.description.rebasing_token_historical_balance_query_failed'),
        shortMessageKey: msg.$t('data_issues.description_short.rebasing_token_historical_balance_query_failed'),
      };
    case 'missing_transaction':
      return {
        ...description,
        messageKey: msg.$t('data_issues.description.rebasing_token_missing_transaction'),
        shortMessageKey: msg.$t('data_issues.description_short.rebasing_token_missing_transaction'),
      };
    case 'unsupported_bucket':
      return {
        ...description,
        messageKey: msg.$t('data_issues.description.rebasing_token_unsupported_bucket'),
        shortMessageKey: msg.$t('data_issues.description_short.rebasing_token_unsupported_bucket'),
      };
  }
}

function describeUnmatchedBridge(issue: DataIssue): IssueDescription | undefined {
  const parsed = UnmatchedBridgePayload.safeParse(issue.payload);
  if (!parsed.success)
    return undefined;
  const payload = parsed.data;
  return {
    amounts: {},
    asset: issue.asset ?? undefined,
    eventIdentifier: payload.eventIdentifier,
    messageKey: payload.direction === 'deposit'
      ? msg.$t('data_issues.description.unmatched_bridge_deposit')
      : msg.$t('data_issues.description.unmatched_bridge_withdrawal'),
    shortMessageKey: payload.direction === 'deposit'
      ? msg.$t('data_issues.description_short.unmatched_bridge_deposit')
      : msg.$t('data_issues.description_short.unmatched_bridge_withdrawal'),
  };
}

function describeInvalidEventAmount(issue: DataIssue): IssueDescription | undefined {
  const parsed = InvalidEventAmountPayload.safeParse(issue.payload);
  if (!parsed.success)
    return undefined;
  const payload = parsed.data;
  return {
    amounts: {
      amount: payload.amount,
    },
    asset: issue.asset ?? undefined,
    eventIdentifier: payload.eventIdentifier,
    messageKey: msg.$t('data_issues.description.invalid_event_amount'),
    shortMessageKey: msg.$t('data_issues.description_short.invalid_event_amount'),
  };
}

const KIND_DESCRIBERS: Partial<Record<IssueKind, (issue: DataIssue) => IssueDescription | undefined>> = {
  [IssueKind.CURRENT_BALANCE_MISMATCH]: describeBalanceMismatch,
  [IssueKind.INCOMPLETE_SWAP]: describeIncompleteSwap,
  [IssueKind.INVALID_EVENT_AMOUNT]: describeInvalidEventAmount,
  [IssueKind.MISSING_COST_BASIS]: describeMissingCostBasis,
  [IssueKind.MISSING_PRICE]: describeMissingPrice,
  [IssueKind.NEGATIVE_BALANCE]: describeNegativeBalance,
  [IssueKind.REBASING_TOKEN]: describeRebasingToken,
  [IssueKind.UNMATCHED_BRIDGE]: describeUnmatchedBridge,
  [IssueKind.UNMATCHED_EXCHANGE_TRANSFER]: describeUnmatchedExchangeTransfer,
};

export function describeIssue(issue: DataIssue): IssueDescription {
  const described = isKnownIssueKind(issue.kind) ? KIND_DESCRIBERS[issue.kind]?.(issue) : undefined;
  return described ?? {
    amounts: {},
    messageKey: msg.$t('data_issues.description.unknown'),
    shortMessageKey: msg.$t('data_issues.description_short.unknown'),
  };
}

/** The balance a negative-balance event started from and fell to, for laying the issue out as values. */
export interface NegativeBalanceValues {
  before: BigNumber;
  after: BigNumber;
  /** The event is a withdrawal from an exchange the user does not track, which has its own remedy. */
  untrackedExchange: boolean;
}

export function negativeBalanceValues(issue: DataIssue): NegativeBalanceValues | undefined {
  if (issue.kind !== IssueKind.NEGATIVE_BALANCE)
    return undefined;
  const parsed = NegativeBalancePayload.safeParse(issue.payload);
  if (!parsed.success)
    return undefined;
  return {
    after: parsed.data.inMemoryNegativeAmount,
    before: parsed.data.derivedBalanceBeforeEvent,
    untrackedExchange: parsed.data.reason === 'untracked_exchange',
  };
}

/** Route name for the dedicated data-issues page. */
export const DATA_ISSUES_ROUTE_NAME = '/history/data-issues/[[tab]]' as const;

/** Builds a route to the data-issues list tab, omitting empty or undefined query entries. */
export function dataIssuesRoute(query?: LocationQueryRaw): RouteLocationRaw {
  const filtered = query
    ? Object.fromEntries(Object.entries(query).filter(([, value]) => value !== undefined))
    : undefined;
  return filtered && Object.keys(filtered).length > 0
    ? { name: DATA_ISSUES_ROUTE_NAME, params: { tab: 'issues' }, query: filtered }
    : { name: DATA_ISSUES_ROUTE_NAME, params: { tab: 'issues' } };
}

/** Resolves an issue's history-event identifier from top-level metadata or its kind-specific payload. */
export function issueEventIdentifier(issue: DataIssue): number | undefined {
  return issue.eventIdentifier ?? describeIssue(issue).eventIdentifier;
}

/** Resolves an issue's history group identifier from top-level metadata or its payload fallback. */
export function issueGroupIdentifier(issue: DataIssue): string | undefined {
  if (issue.groupIdentifier)
    return issue.groupIdentifier;
  const raw = issue.payload?.groupIdentifier;
  return typeof raw === 'string' && raw.length > 0 ? raw : undefined;
}

const HIGHLIGHTED_EVENT_KINDS: ReadonlySet<IssueKind> = new Set([
  IssueKind.NEGATIVE_BALANCE,
  IssueKind.INVALID_EVENT_AMOUNT,
  IssueKind.REBASING_TOKEN,
  IssueKind.MISSING_PRICE,
  IssueKind.MISSING_COST_BASIS,
  IssueKind.INCOMPLETE_SWAP,
]);

/**
 * Deep-link to the offending history event for an issue, or `undefined` when the
 * issue carries no event identifier. For highlighted issue kinds the events view
 * needs both `highlightedNegativeBalanceEvent` (the event) and
 * `targetGroupIdentifier` (its group) to page to and highlight the row, so we pass
 * both when a group identifier is present. A missing price can refer to an event stored
 * under a different asset from its accounting bucket, so only other kinds filter by asset.
 *
 * An unmatched exchange transfer opens the asset movement matching dialog only when
 * `assetMovementMatching` says the user has that premium feature: every write in that dialog
 * needs it, so without it the events view pages to the transfer's group and highlights it instead.
 */
export function relatedEventRoute(
  issue: DataIssue,
  { assetMovementMatching = false }: { readonly assetMovementMatching?: boolean } = {},
): RouteLocationRaw | undefined {
  const eventIdentifier = issueEventIdentifier(issue);
  if (eventIdentifier === undefined)
    return undefined;

  const name = '/history/events/';
  if (issue.kind === IssueKind.UNMATCHED_BRIDGE)
    return { name, query: { openMatchBridgesDialog: 'true' } };
  if (issue.kind === IssueKind.UNMATCHED_EXCHANGE_TRANSFER && assetMovementMatching)
    return { name, query: { openMatchAssetMovementsDialog: 'true' } };

  const query = highlightQuery(issue, eventIdentifier);
  return Object.keys(query).length > 0 ? { name, query } : { name };
}

/**
 * The query that names the kind of issue an event is highlighted for.
 *
 * @remarks
 * A negative balance adds nothing: it is what the events view says about a highlight without a kind.
 */
export function highlightedIssueKindQuery(kind: string | null | undefined): Record<string, string> {
  return kind && kind !== IssueKind.NEGATIVE_BALANCE ? { highlightedIssueKind: kind } : {};
}

/**
 * The events view query that pages to and highlights an issue's event, filtered to its asset.
 *
 * @remarks
 * An unmatched exchange transfer highlights its whole group in the neutral group colour: the
 * event highlight would label it as the event where a balance went negative.
 */
function highlightQuery(issue: DataIssue, eventIdentifier: number): Record<string, string> {
  const query: Record<string, string> = {};
  const groupIdentifier = issueGroupIdentifier(issue);
  if (issue.kind === IssueKind.UNMATCHED_EXCHANGE_TRANSFER || issue.kind === IssueKind.CURRENT_BALANCE_MISMATCH) {
    if (groupIdentifier) {
      query.highlightedGroupIdentifier = groupIdentifier;
      query.targetGroupIdentifier = groupIdentifier;
    }
  }
  else if (isKnownIssueKind(issue.kind) && HIGHLIGHTED_EVENT_KINDS.has(issue.kind)) {
    query.highlightedNegativeBalanceEvent = eventIdentifier.toString();
    Object.assign(query, highlightedIssueKindQuery(issue.kind));
    if (groupIdentifier)
      query.targetGroupIdentifier = groupIdentifier;
  }

  if (issue.asset && issue.kind !== IssueKind.MISSING_PRICE)
    query.asset = issue.asset;

  return query;
}

function toTimelineItem(attempt: AutoRemediationAttempt): RemediationTimelineItem {
  return {
    attribution: attempt.attribution,
    changedTransactionCount: attempt.changedTransactionCount,
    customizedTransactionCount: attempt.customizedTransactionCount,
    outcome: attempt.outcome,
    result: attempt.result,
    strategy: attempt.strategy,
    success: attempt.success,
    timestamp: attempt.timestamp,
    transactions: attempt.transactions,
  };
}

/**
 * Maps the raw auto-remediation attempts into ordered timeline items. Attempts
 * that carry a timestamp are shown oldest-first; the order of timestamp-less
 * attempts (older backend rows) is preserved.
 */
export function toTimelineItems(issue: DataIssue): RemediationTimelineItem[] {
  return issue.autoRemediationAttempts.map(toTimelineItem).sort((a, b) => {
    const left = pipe(fromNullable(a.timestamp), option => getOr(option, 0));
    const right = pipe(fromNullable(b.timestamp), option => getOr(option, 0));
    return left - right;
  });
}
