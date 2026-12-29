import type { ResultAsync, RetryOptions } from 'plainfp/result-async';
import type { ActivityId, ActivityKind, ActivitySteps, ActivityText, GroupId } from '../types';
import type { TaskError } from '@/modules/core/tasks/task-result';

/**
 * Every lane whose name is fixed at author time. Derived from the consts below so each name is
 * written once: a cap can only be keyed by a lane that exists, and a typo like `balnces` is a
 * compile error rather than a silent fallback to the default cap, which would otherwise surface
 * only as unexplained concurrency.
 */
type StaticLane =
  | typeof DEFAULT_LANE
  | typeof BALANCES_LANE
  | typeof BANK_BALANCES_LANE
  | typeof EXCHANGE_LANE
  | typeof SESSION_LANE
  | typeof UMBRELLA_LANE
  | typeof BITCOIN_SYNC_LANE
  | typeof SOLANA_SYNC_LANE
  | typeof CHAIN_SYNC_LANE
  | typeof DECODE_LANE
  | typeof PRICE_REFRESH_LANE
  | typeof BACKGROUND_LANE;

/**
 * Prefixes for lanes minted per entity, where the full name is only known at runtime
 * (`tx-sync:<chain>`). Also derived from its consts, so a family cap cannot be keyed by a prefix no
 * producer ever mints.
 */
export type LaneFamily =
  | typeof ACCOUNT_SYNC_LANE_PREFIX
  | typeof DETECT_LANE_PREFIX
  | typeof EXCHANGE_EVENTS_LANE_PREFIX
  | typeof BANK_EVENTS_LANE_PREFIX
  | typeof ACCOUNTS_ADD_LANE_PREFIX
  | typeof ACCOUNTS_REMOVE_LANE_PREFIX;

/** A lane minted from a family: the prefix is checked, the entity part is free. */
export type FamilyLane = `${LaneFamily}${string}`;

/** A concurrency lane. Activities in the same lane share a per-lane cap (see {@link LaneCaps}). */
export type Lane = StaticLane | FamilyLane;

/** Build a per-entity lane from a declared family, so the prefix can never drift from the caps. */
export function familyLane(family: LaneFamily, entity: string): FamilyLane {
  return `${family}${entity}`;
}

export const DEFAULT_LANE = 'default';

/**
 * Blockchain-balance refreshes + token detection run here; capped at 2 to mirror the old
 * `BalanceQueueService` `maxConcurrency`.
 *
 * Balance *hydration* (reading a chain back out of the user's own database) has no lane here
 * and must not be given one. It is not work: no task-centre row, no cancel, no progress. Its bound
 * is `allWithConcurrency` inside `useBalanceHydration`, which is what makes the {@link DECODE_LANE}
 * trap structurally unavailable rather than merely avoided.
 */
export const BALANCES_LANE = 'balances';

/** Exchange balance + savings queries run here; capped at 2, a pool separate from {@link BALANCES_LANE}. */
export const EXCHANGE_LANE = 'exchange';

/**
 * Bank balance queries run here; capped at 2, a pool of their own. A bank can hold its query open
 * on a slow round trip or a TAN, which must not keep an exchange from refreshing.
 */
export const BANK_BALANCES_LANE = 'bank-balances';

/**
 * Price refreshes run here, capped at 1: each one ends by writing the prices it fetched into the
 * balances, so two at once would race those writes. A second refresh queues behind the first.
 */
export const PRICE_REFRESH_LANE = 'price-refresh';

/**
 * Unlocking a session: login and account creation. On its own lane because session work must
 * never queue behind user data: everything else in the app exists only once a session is up, so
 * sharing a pool with it means a stalled query can keep a user from signing in at all.
 */
export const SESSION_LANE = 'session';

/**
 * Umbrella activities that await children run here, never alongside them. A parent holding a slot in
 * the same lane as the children it waits for throttles them, and at a cap of 1 it would deadlock.
 * Nothing in this lane does work itself, so the cap only has to exceed the number of umbrellas.
 */
export const UMBRELLA_LANE = 'umbrella';

/** Independent account queues use the scheduler's default cap for each provider. */
export const BITCOIN_SYNC_LANE = 'bitcoin-sync';

export const SOLANA_SYNC_LANE = 'solana-sync';

/** At most two EVM or EVM-like chain groups can sync at once. */
export const CHAIN_SYNC_LANE = 'chain-sync';

/**
 * Every transaction decode runs here, capped at 2.
 *
 * Do not lower this to 1. Concurrency belongs to the lane alone: a limiter wrapped around a call
 * that already submits here is captured by the inner cap and silently becomes dead, which is how
 * redecode throughput was once halved without anything reporting a change.
 */
export const DECODE_LANE = 'decode';

/**
 * Mirrors of the backend task manager's own tasks run here. The backend runs them whatever the
 * frontend does, so the lane's cap must never queue one: a mirror held back would show a task as
 * waiting while it already runs. The cap is set far above what the task manager runs at once.
 */
export const BACKGROUND_LANE = 'background';

/**
 * Family prefix for EVM and EVM-like account lanes (`tx-sync:<chain>`). Capped per chain, so two
 * accounts sync at once *on each chain* rather than two across all of them.
 */
export const ACCOUNT_SYNC_LANE_PREFIX = 'tx-sync:';

/**
 * Family prefix for the per-chain token-detection lanes (`detect:<chain>`).
 *
 * Detection must NOT share {@link BALANCES_LANE} with the chain job that awaits it. The chain
 * job holds a balances slot for its whole body, so children queued on the same lane could never get
 * one and the refresh deadlocks until the tab is reloaded.
 */
export const DETECT_LANE_PREFIX = 'detect:';

/**
 * Family prefix for the per-location exchange lanes (`exchange-events:<location>`). Capped at 1 per
 * location so one exchange's accounts query in sequence, with the family's active cap deciding how
 * many locations run at once, the shape the old `awaitGroupedExecution(..., 2)` produced by hand.
 * A flat lane cap could not express it: two slots would happily go to the same exchange.
 */
export const EXCHANGE_EVENTS_LANE_PREFIX = 'exchange-events:';

/**
 * Family prefix for the per-bank event lanes (`bank-events:<location>`), shaped like
 * {@link EXCHANGE_EVENTS_LANE_PREFIX}: one bank's connections query in sequence, two banks at once.
 */
export const BANK_EVENTS_LANE_PREFIX = 'bank-events:';

/**
 * Family prefix for the per-chain account-addition lanes (`accounts-add:<chain>`). Capped at 2 per
 * chain rather than 2 overall: a flat lane would serialize additions across unrelated chains.
 */
export const ACCOUNTS_ADD_LANE_PREFIX = 'accounts-add:';

/**
 * Family prefix for the per-chain account-removal lanes (`accounts-remove:<chain>`). Capped at 1 per
 * chain *and* 1 active lane, so removing one address from several chains stays fully serial.
 *
 * Its own family rather than a share of {@link ACCOUNTS_ADD_LANE_PREFIX}: an addition and a removal
 * are independent operations on different addresses, so pooling them would make a removal wait on an
 * unrelated addition. They contend for the same chain only in the sense every chain call does, which
 * is a per-chain budget question, not a reason to serialize the two against each other.
 */
export const ACCOUNTS_REMOVE_LANE_PREFIX = 'accounts-remove:';

/** Push live step progress for a running activity. Pure no-op-safe; calling after the spec
 *  settles is harmless (ignored by the orchestrator). */
export type ReportProgress = (steps: ActivitySteps) => void;

/**
 * Scheduling priority within a lane. Higher wins when a lane slot frees and several queued
 * activities are eligible; equal priorities fall back to insertion order (FIFO). Tag
 * user-initiated work {@link Priority.USER} so it jumps queued background work.
 */
export const Priority = {
  BACKGROUND: 0,
  NORMAL: 1,
  USER: 2,
} as const;

export type Priority = (typeof Priority)[keyof typeof Priority];

export const DEFAULT_PRIORITY: Priority = Priority.NORMAL;

/**
 * "Work matching this selector completing makes me stale." `parts` narrows the match to a specific
 * activity. Matching is by id prefix on a separator boundary, the same rule
 * {@link cancelByPrefix} uses, so a producer's parameters discriminate the edge without any
 * predicate: `{ kind: PURGE, parts: ['transactions'] }` fires for `purge:transactions` and not for
 * `purge:module:aave`. Omitting `parts` matches every activity of the kind.
 */
export interface StaleAfterEdge {
  readonly kind: ActivityKind;
  readonly parts?: readonly (string | number)[];
}

/**
 * Everything the orchestrator needs to run, track, cancel and label one unit of work. A
 * producer builds a spec and hands it to {@link createTaskOrchestrator}'s `submit`. The work
 * itself stays in the producer; the orchestrator owns scheduling/lifecycle/cancellation.
 */
export interface ActivitySpec<T = unknown> {
  readonly id: ActivityId;
  readonly kind: ActivityKind;
  /** i18n, human readable. */
  readonly title: string;
  /** See {@link ActivityText}: a formatted value, or a key resolved where it is rendered. */
  readonly subtitle?: ActivityText;
  /** Optional cancellable batch (issue #10955). */
  readonly group?: GroupId;
  /** Defaults to {@link DEFAULT_LANE}. */
  readonly lane?: Lane;
  /** Scheduling priority within the lane; defaults to {@link DEFAULT_PRIORITY}. */
  readonly priority?: Priority;
  /**
   * Whether the user asked for this run, as opposed to a login load, a schedule or an automatic
   * fetch. Only a job's root is read, so a producer may set it on every activity of the run; that
   * matters where a one-item batch has no umbrella and its only child becomes the root.
   *
   * @remarks
   * Deliberately separate from {@link priority}: `Priority.USER` changes scheduling (it jumps the
   * lane queue and skips the balance pause during a history sync), which is wrong for work such as
   * a redecode that the user started but that should queue like any other. This
   * flag changes only how the dock presents the job: it ranks first and opens the panel.
   */
  readonly userStarted?: boolean;
  /** Must all be terminal for this activity to become eligible to start. */
  readonly deps?: readonly ActivityId[];
  /**
   * The activity this one is a part of. Lets the whole tree be read off the specs, so a producer
   * that submits its work up front is inspectable before any of it runs, and gates one thing: a
   * child never starts before its parent has. Ordering *within* a parent is still {@link deps} and
   * the lane caps; this only stops a queued tree from running bottom-up.
   */
  readonly parent?: ActivityId;
  /**
   * Declares what invalidates this activity's data. When any matching activity *completes*, this
   * one's freshness is dropped, so `everCompleted` reads false and the next guarded fetch is
   * admitted. Nothing is re-run: the orchestrator only marks, the view decides. Work nobody is
   * watching stays asleep.
   *
   * The dependency is declared by the *consumer*, so a producer never imports the modules that
   * happen to derive from it, and the causal graph is inspectable from the specs themselves.
   */
  readonly staleAfter?: readonly StaleAfterEdge[];
  /** Whether the controller may re-run it once terminal (default false). */
  readonly rerunnable?: boolean;
  /**
   * Runs the work. Returns a {@link ResultAsync} so failures are values, not throws. The
   * producer wraps `runTask` via `fromTaskResult`. `report` pushes optional step progress, and
   * `rerun` says this run repeats an earlier one.
   */
  readonly run: (report: ReportProgress, rerun: boolean) => ResultAsync<T, TaskError>;
  /** Aborts in-flight work (request/task). Absent ⇒ the activity is not cancellable while
   *  running (queued cancellation still works). */
  readonly cancel?: () => void;
  /**
   * Tear down side resources the producer set up for this activity (a poll interval, a
   * subscription). Run once when the activity settles (on completion, failure, and both
   * cancel-while-running *and* cancel-while-queued, where `run` never executes), so producers don't
   * need a `try/finally`
   * around `submitTask`. Re-armed on re-run.
   */
  readonly cleanup?: () => void;
  readonly retry?: RetryOptions;
  readonly timeoutMs?: number;
  /**
   * Run this work through the orchestrator but keep it out of the task-center render model. The
   * spine still schedules, tracks, cancels and cleans it up as usual; only the reactive
   * projection drops it (see `use-task-orchestrator.ts`). For unlock-time work (login,
   * account creation) that must not leave a stale entry once the shell mounts.
   */
  readonly ephemeral?: boolean;
  /**
   * Forget the activity (see `TaskOrchestrator.forget`) once it settles without needing attention.
   * For a mirror of work the frontend does not own, whose clean end nobody reads, so a session of
   * such runs does not pile up settled records. Failures and skips asking for attention stay, for
   * the user to see.
   */
  readonly forgetUnlessFailed?: boolean;
  /**
   * This activity only *groups* other work and produces no data of its own, so it writes no
   * completion-ledger entry.
   *
   * `everCompleted` for a kind must mean "we have data", not "a run happened". A fan-out umbrella
   * settles COMPLETE whenever its children settle (`allSettled`, so a failure belongs to the subject
   * that failed), so an umbrella sharing its children's kind writes a success even when **every**
   * child FAILED, leaving the dashboard a settled, empty portfolio instead of an error state.
   *
   * Opt-in, never blanket: `HISTORY_SYNC`'s umbrella *is* the subject for its kind and its ledger
   * entry is load-bearing, so silencing that one would re-sync history every time.
   */
  readonly container?: boolean;
  /**
   * Marks work that deletes data before re-deriving it, so the eligibility rules can keep it from
   * overlapping work that writes to the same rows. Everything else may overlap harmlessly (the
   * backend serialises writes, matching holds its own locks and decoding is idempotent), so this
   * is the one exclusion worth expressing. Declared by a flow via `HistoryFlow.resets`.
   */
  readonly resets?: boolean;
}

/** Per-lane concurrency caps; lanes not listed use the default cap. */
export type LaneCaps = Partial<Readonly<Record<Lane, number>>>;

/**
 * Caps for *families* of lanes, keyed by id prefix. Producers that mint a lane per entity (one per
 * chain, say) cannot enumerate their lane names up front, so an exact-name cap can never reach
 * them and they would all silently take the default. A family caps every lane whose name starts
 * with the prefix, each lane still holding its own independent slots.
 *
 * Resolution order is exact name, then the longest matching prefix, then the default cap.
 */
export type LaneFamilyCaps = Partial<Readonly<Record<LaneFamily, number>>>;

/**
 * How many *distinct lanes* within a family may run at once, keyed by the same id prefix as
 * {@link LaneFamilyCaps}. Where a family cap bounds work *within* each lane, this bounds how many
 * lanes are live at all.
 *
 * Needed because producers submit their whole tree up front: with every per-entity activity queued
 * from the start, a per-lane cap alone lets every entity progress at once (two accounts on each of
 * ten chains is twenty concurrent requests). The shape is `active lanes × per-lane cap`.
 */
export type LaneFamilyActiveCaps = Partial<Readonly<Record<LaneFamily, number>>>;
