import type { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import type { DataIssueError } from '@/modules/history/data-issues/types';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, readonly, type Ref, shallowRef, watch } from 'vue';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { captureSession, onSessionEnd } from '@/modules/core/session/session-lifecycle';
import {
  type HistoricalBalanceProcessingProgress,
  useHistoricalBalanceProcessingStore,
} from '@/modules/history/balances/use-historical-balance-processing-store';
import { useHistoricalBalances } from '@/modules/history/balances/use-historical-balances';
import { useDataIssuesApi } from '@/modules/history/data-issues/api/use-data-issues-api';
import { IssueState } from '@/modules/history/data-issues/constants';
import { type AccountingHealth, AccountingHealthStatus } from '@/modules/history/data-issues/schemas';
import { useDataIssuesHealthStore } from '@/modules/history/data-issues/use-data-issues-health-store';

/** Plain snapshot passed to {@link DataIssuesProcessingState} so views don't forward 8 separate props. */
export interface DataIssuesProcessingSnapshot {
  readonly active: boolean;
  readonly costBasisPending?: boolean;
  readonly costBasisStalledReason?: string;
  readonly failed: boolean;
  readonly failure?: string;
  readonly hasCompletedFirstPass: boolean;
  readonly notStarted: boolean;
  readonly pendingDecodingCount: number;
  readonly phase?: HistoricalBalanceProcessingPhase;
  readonly progress?: HistoricalBalanceProcessingProgress;
}

export interface UseDataIssuesHealthReturn {
  hasCompletedFirstPass: ComputedRef<boolean>;
  health: Readonly<Ref<AccountingHealth | undefined>>;
  healthError: Readonly<Ref<DataIssueError | undefined>>;
  healthFailed: Readonly<Ref<boolean>>;
  /** Whether the inbox may affirm all clear after checking processing and profile-wide issues. */
  isHealthCurrent: ComputedRef<boolean>;
  isProcessingActive: ComputedRef<boolean>;
  /** True while history processing is unprocessed, stale/pending, running, or failed. */
  isWaitingForProcessing: ComputedRef<boolean>;
  pendingDecodingCount: ComputedRef<number>;
  processingFailure: ComputedRef<string | undefined>;
  processingHasFailed: ComputedRef<boolean>;
  processingNotStarted: Readonly<Ref<boolean>>;
  processingPhase: Readonly<Ref<HistoricalBalanceProcessingPhase | undefined>>;
  processingProgress: Readonly<Ref<HistoricalBalanceProcessingProgress | undefined>>;
  processingStatus: ComputedRef<DataIssuesProcessingSnapshot>;
  processNow: () => Promise<void>;
  /** Open issues across the profile, including prices omitted from the default inbox. */
  profileOpen: ComputedRef<number | undefined>;
  refreshHealth: () => Promise<void>;
}

/** The health fetch whose request is currently out, if any. */
let inFlightHealth: Promise<void> | undefined;

/** The one follow-up refresh shared by everyone who asked during {@link inFlightHealth}. */
let queuedHealth: Promise<void> | undefined;

onSessionEnd('data-issues-health', () => {
  inFlightHealth = undefined;
  queuedHealth = undefined;
});

/** A balance mismatch can take precedence over a stale cost basis in the overall status. */
function hasPendingWork(processing: AccountingHealth['processing']): boolean {
  return processing === undefined
    || processing.lastProcessingTsS === null
    || processing.staleFromTsMs !== null
    || processing.hasUnprocessedEvents
    || processing.costBasisPending === true
    || !!processing.costBasisStalledReason;
}

/**
 * Tracks whether history processing has completed and is current before Data Issues may affirm
 * accounting health, and owns the inline "Process now" action when a pass is outstanding.
 */
export function useDataIssuesHealth(): UseDataIssuesHealthReturn {
  const { getAccountingHealth } = useDataIssuesApi();
  const healthStore = useDataIssuesHealthStore();
  const { checkedPass, health: snapshotForPass, healthError, healthFailed } = storeToRefs(healthStore);
  const processingStore = useHistoricalBalanceProcessingStore();
  const {
    historicalBalanceProcessingCompleted,
    historicalBalanceProcessingFailed,
    processingError,
    processingFailed,
    processingPhase,
    processingProgress,
    processingRunning,
  } = storeToRefs(processingStore);
  const { triggerHistoricalBalancesProcessing } = useHistoricalBalances();

  const triggerState = shallowRef<'idle' | 'running'>('idle');
  const processingNotStarted = shallowRef<boolean>(false);
  const localFailed = shallowRef<boolean>(false);
  const localFailure = shallowRef<string>();

  const health = computed<AccountingHealth | undefined>(() =>
    !get(healthFailed) && get(checkedPass) === get(historicalBalanceProcessingCompleted) ? get(snapshotForPass) : undefined,
  );
  const pendingDecodingCount = computed<number>(() => get(health)?.pendingDecoding?.total ?? 0);

  const isFeatureDisabled = computed<boolean>(() => {
    const snapshot = get(health);
    return snapshot !== undefined && (!snapshot.featureEnabled || snapshot.status === AccountingHealthStatus.DISABLED);
  });

  const hasCompletedFirstPass = computed<boolean>(() => {
    const snapshot = get(health);
    if (!snapshot || get(isFeatureDisabled) || !snapshot.processing)
      return false;
    return snapshot.status !== AccountingHealthStatus.UNPROCESSED && snapshot.processing.lastProcessingTsS !== null;
  });

  const isProcessingActive = computed<boolean>(() =>
    get(processingRunning)
    || get(processingPhase) !== undefined
    || get(triggerState) === 'running'
    || get(health)?.processing?.active === true,
  );

  const isProcessingPending = computed<boolean>(() => {
    const snapshot = get(health);
    if (!snapshot || get(isFeatureDisabled))
      return false;
    return snapshot.status === AccountingHealthStatus.UNPROCESSED
      || snapshot.status === AccountingHealthStatus.PROCESSING_PENDING
      || hasPendingWork(snapshot.processing)
      || get(pendingDecodingCount) > 0;
  });

  const processingHasFailed = computed<boolean>(() =>
    !get(processingNotStarted) && get(triggerState) === 'idle' && (get(localFailed) || get(processingFailed)),
  );
  const processingFailure = computed<string | undefined>(() => get(localFailure) ?? get(processingError));

  const isWaitingForProcessing = computed<boolean>(() =>
    !get(isFeatureDisabled) && (
      get(isProcessingActive) || get(isProcessingPending) || get(processingHasFailed) || get(processingNotStarted)
    ),
  );

  const profileOpen = computed<number | undefined>(() => get(health)?.issues?.counts.reduce(
    (total, { count, state }) => state === IssueState.OPEN ? total + count : total,
    0,
  ));

  const isHealthCurrent = computed<boolean>(() =>
    get(health)?.status === AccountingHealthStatus.HEALTHY
    && (get(health)?.issues?.openTotal ?? 0) === 0
    && !get(isFeatureDisabled) && !get(isWaitingForProcessing),
  );

  const processingStatus = computed<DataIssuesProcessingSnapshot>(() => ({
    active: get(isProcessingActive),
    costBasisPending: get(health)?.processing?.costBasisPending,
    costBasisStalledReason: get(health)?.processing?.costBasisStalledReason ?? undefined,
    failed: get(processingHasFailed),
    failure: get(processingFailure),
    hasCompletedFirstPass: get(hasCompletedFirstPass),
    notStarted: get(processingNotStarted),
    pendingDecodingCount: get(pendingDecodingCount),
    phase: get(processingPhase),
    progress: get(processingProgress),
  }));

  async function fetchAndStore(): Promise<void> {
    const sameSession = captureSession();
    const pass = get(historicalBalanceProcessingCompleted);
    const result = await getAccountingHealth();
    if (!sameSession() || pass !== get(historicalBalanceProcessingCompleted))
      return;

    if (result.ok) {
      healthStore.setHealth(result.value, pass);
      return;
    }

    if (!isRequestCancellation(result.error.cause))
      healthStore.markHealthFailed(result.error);
  }

  /**
   * Fetches the backend accounting health snapshot, coalescing concurrent callers so a burst of
   * reloads runs at most one follow-up after an in-flight request.
   */
  const refreshHealth = async (): Promise<void> => {
    if (inFlightHealth) {
      const current = inFlightHealth;
      queuedHealth ??= (async (): Promise<void> => {
        await current;
        queuedHealth = undefined;
        await refreshHealth();
      })();
      return queuedHealth;
    }

    const run = fetchAndStore().finally(() => {
      if (inFlightHealth === run)
        inFlightHealth = undefined;
    });
    inFlightHealth = run;
    return run;
  };

  async function processNow(): Promise<void> {
    set(localFailed, false);
    set(localFailure, undefined);
    set(processingNotStarted, false);
    set(triggerState, 'running');
    const completedBefore = get(historicalBalanceProcessingCompleted);
    const failedBefore = get(historicalBalanceProcessingFailed);
    try {
      const started = await triggerHistoricalBalancesProcessing();
      if (!started) {
        set(triggerState, 'idle');
        set(processingNotStarted, true);
      }
      else if (
        get(historicalBalanceProcessingCompleted) !== completedBefore
        || get(historicalBalanceProcessingFailed) !== failedBefore
      ) {
        set(triggerState, 'idle');
      }
    }
    catch (error: unknown) {
      set(triggerState, 'idle');
      set(localFailed, true);
      set(localFailure, error instanceof Error ? error.message : String(error));
    }
  }

  watch(historicalBalanceProcessingCompleted, () => {
    set(triggerState, 'idle');
    set(processingNotStarted, false);
    set(localFailed, false);
    set(localFailure, undefined);
  });

  watch(historicalBalanceProcessingFailed, () => {
    set(triggerState, 'idle');
    set(processingNotStarted, false);
  });

  watch(processingRunning, (running) => {
    if (running) {
      set(processingNotStarted, false);
      set(localFailed, false);
      set(localFailure, undefined);
    }
    else if (get(triggerState) === 'running') {
      set(triggerState, 'idle');
    }
  });

  return {
    hasCompletedFirstPass,
    health,
    healthError: readonly(healthError),
    healthFailed: readonly(healthFailed),
    isHealthCurrent,
    isProcessingActive,
    isWaitingForProcessing,
    pendingDecodingCount,
    processingFailure,
    processingHasFailed,
    processingNotStarted: readonly(processingNotStarted),
    processingPhase: readonly(processingPhase),
    processingProgress: readonly(processingProgress),
    processingStatus,
    processNow,
    profileOpen,
    refreshHealth,
  };
}
