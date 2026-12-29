import type { TransactionsQueryStatus } from '@/modules/core/messaging/types';
import type { OnlineHistoryEventsQueryType } from '@/modules/history/events/schemas';
import { TransactionChainType } from '@/modules/history/events/event-payloads';
import { defineActivity } from '@/modules/task-center/core/activity-descriptor';
import {
  ACCOUNT_SYNC_LANE_PREFIX,
  BANK_EVENTS_LANE_PREFIX,
  BITCOIN_SYNC_LANE,
  CHAIN_SYNC_LANE,
  EXCHANGE_EVENTS_LANE_PREFIX,
  familyLane,
  type Lane,
  SOLANA_SYNC_LANE,
  UMBRELLA_LANE,
} from '@/modules/task-center/core/orchestrator/spec';
import { type ActivityId, ActivityKind, activityParts } from '@/modules/task-center/core/types';

/**
 * The identities of everything a history refresh is made of.
 *
 * Shared between the flow declaration, which names these before any of them exists, and the
 * producers that submit them. Composing the same id in both places would not fail loudly if the
 * two drifted: the children would simply stop being gated by, and counted toward, the umbrella
 * that claims them.
 *
 * Declared as descriptors so the lane travels with the id. A chain and its accounts are the same
 * kind and share a key prefix, which is what lets a per-chain reader cover both.
 */

interface ChainSyncSubject {
  readonly chain: string;
  /** Used only for scheduling and excluded from activity IDs. */
  readonly type?: TransactionChainType;
}

/** Bitcoin and Solana do not share Etherscan's rate limit. */
function independentAccountLane({ type }: ChainSyncSubject): Lane | undefined {
  if (type === TransactionChainType.BITCOIN)
    return BITCOIN_SYNC_LANE;
  if (type === TransactionChainType.SOLANA)
    return SOLANA_SYNC_LANE;
  return undefined;
}

/** One account's sync, within its chain. */
export interface AccountSyncSubject extends ChainSyncSubject {
  readonly address: string;
}

/**
 * What an account's sync carries beyond its status and its progress.
 *
 * Deliberately small. How far the query has got is `steps` on the activity, because the record
 * already owns progress and a second copy here would be the duplication `DetailShape` bans. What is
 * left is what steps cannot say: the absolute range being queried, which the panel renders as
 * "from to", and which sub-query is running.
 */
export interface AccountSyncDetail {
  /** The queried range, `[from, cursor]`, in seconds. Absent for a chain that sends no period. */
  readonly period?: readonly [number, number];
  /** The far end of the range, so the panel can render the target rather than only the cursor. */
  readonly windowEnd?: number;
  /** Which sub-query is running, as the backend's own step. */
  readonly queryStep: TransactionsQueryStatus;
}

/** One connected exchange. */
export interface ExchangeEventsSubject {
  readonly location: string;
  readonly name: string;
}

/**
 * What an exchange's event query carries beyond its status.
 *
 * All detail and no progress, unlike {@link AccountSyncDetail}. A status update names the sub-range
 * it is *about to* query rather than how far through the whole query it has reached, and the
 * backend walks those ranges without saying how many there are. Nothing in the stream is a cursor,
 * so any percentage built from it would be invented; the range is worth rendering, a made-up bar is
 * not.
 */
export interface ExchangeEventsDetail {
  /** The sub-range being queried, `[from, to]`, in seconds. Absent until the first status update. */
  readonly period?: readonly [number, number];
  /** Which query this is, as the backend's own type. */
  readonly eventType: string;
}

/**
 * The umbrella of a whole history refresh. A singleton: one refresh at a time, which `submitTask`
 * dedup enforces from every surface. On the umbrella lane, so waiting for its children never holds
 * one of their slots.
 */
export const historySyncActivity = defineActivity<void, readonly []>({
  key: () => [],
  kind: ActivityKind.HISTORY_SYNC,
  lane: () => UMBRELLA_LANE,
});

/**
 * One chain's sync: the group its accounts and its decode hang from.
 *
 * Its key is the leading slice of {@link accountSyncActivity}'s, so the chain row's id is also the
 * prefix its accounts sit under, and a reader asking about a chain covers the whole group.
 */
export const chainSyncActivity = defineActivity<ChainSyncSubject, readonly [string]>({
  key: subject => [subject.chain],
  kind: ActivityKind.TX_SYNC,
  lane: subject => independentAccountLane(subject) ? UMBRELLA_LANE : CHAIN_SYNC_LANE,
});

/** EVM accounts share a per-chain limit. Bitcoin and Solana each have their own queue. */
export const accountSyncActivity = defineActivity<AccountSyncSubject, readonly [string, string], AccountSyncDetail>({
  key: subject => [subject.chain, subject.address],
  kind: ActivityKind.TX_SYNC,
  lane: subject => independentAccountLane(subject) ?? familyLane(ACCOUNT_SYNC_LANE_PREFIX, subject.chain),
});

/** One connected exchange's event query. */
export const exchangeEventsActivity = defineActivity<ExchangeEventsSubject, readonly [string, string], ExchangeEventsDetail>({
  key: subject => [subject.location, subject.name],
  kind: ActivityKind.EXCHANGE_EVENTS,
  lane: subject => familyLane(EXCHANGE_EVENTS_LANE_PREFIX, subject.location),
});

/**
 * One bank connection's transaction sync. Same subject and detail as an exchange, and the backend
 * streams the same status frames for it.
 *
 * @remarks
 * A bank's `location` is its connector, such as `fints`, which is also what those frames name; the
 * balances and events of every bank sit under the one `banks` location.
 */
export const bankEventsActivity = defineActivity<ExchangeEventsSubject, readonly [string, string], ExchangeEventsDetail>({
  key: subject => [subject.location, subject.name],
  kind: ActivityKind.BANK_EVENTS,
  lane: subject => familyLane(BANK_EVENTS_LANE_PREFIX, subject.location),
});

/** What a running online-event query streams beyond its progress. */
export interface OnlineEventsDetail {
  /** The seconds it is waiting out a rate limit for; absent while it is not waiting. */
  readonly waitingSeconds?: number;
}

/**
 * One online-event query (withdrawals, block productions).
 *
 * No lane: these are few and independent, and run unthrottled today.
 */
export const onlineEventsActivity = defineActivity<{ queryType: OnlineHistoryEventsQueryType }, readonly [string], OnlineEventsDetail>({
  key: subject => [subject.queryType],
  kind: ActivityKind.ONLINE_EVENTS,
});

/**
 * The connection an exchange or bank events id names.
 *
 * @remarks
 * The name is chosen by the user and may contain the id separator, so it is read as everything
 * after the location rather than as one part; `activityParts` would split "Kraken: main" in two.
 *
 * @returns `undefined` for an id the descriptor does not mint
 */
export function eventsConnectionOf(
  descriptor: typeof exchangeEventsActivity | typeof bankEventsActivity,
  id: ActivityId,
): ExchangeEventsSubject | undefined {
  const [location] = activityParts(id);
  if (location === undefined)
    return undefined;

  const head = descriptor.id({ location, name: '' });
  const subject = { location, name: id.slice(head.length) };
  return id.startsWith(head) && descriptor.id(subject) === id ? subject : undefined;
}

/** One chain's sync. See {@link chainSyncActivity}. */
export function chainSyncActivityId(chain: string): ActivityId {
  return chainSyncActivity.id({ chain });
}

/** One account's sync within its chain. See {@link accountSyncActivity}. */
export function accountSyncActivityId(chain: string, address: string): ActivityId {
  return accountSyncActivity.id({ address, chain });
}

/** One connected exchange's event query. See {@link exchangeEventsActivity}. */
export function exchangeEventsActivityId(location: string, name: string): ActivityId {
  return exchangeEventsActivity.id({ location, name });
}

/** One bank connection's transaction sync. See {@link bankEventsActivity}. */
export function bankEventsActivityId(connector: string, name: string): ActivityId {
  return bankEventsActivity.id({ location: connector, name });
}

/** One online-event query. See {@link onlineEventsActivity}. */
export function onlineEventsActivityId(queryType: OnlineHistoryEventsQueryType): ActivityId {
  return onlineEventsActivity.id({ queryType });
}
