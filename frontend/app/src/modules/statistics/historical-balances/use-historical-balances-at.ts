import { startPromise } from '@shared/utils';
import { watchImmediate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, type DeepReadonly, type MaybeRefOrGetter, readonly, type Ref, ref, shallowRef, toValue, watch } from 'vue';
import { useHistoricalBalancesApi } from '@/modules/balances/api/use-historical-balances-api';
import { logger } from '@/modules/core/common/logging/logging';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import { historicalBalancesActivity } from '@/modules/history/balances/historical-balances.activity';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useHistoryEventsStatus } from '@/modules/history/events/use-history-events-status';
import { useHistoryStore } from '@/modules/history/use-history-store';
import { useSyncCompleted } from '@/modules/shell/sync-progress/use-sync-completed';
import { groupByAsset, type HistoricalAssetGroup } from '@/modules/statistics/historical-balances/historical-balances-grouping';
import { isTerminalStatus } from '@/modules/task-center/core/status';
import { useTaskOrchestrator } from '@/modules/task-center/use-task-orchestrator';

interface UseHistoricalBalancesAtReturn {
  groups: ComputedRef<HistoricalAssetGroup[]>;
  /**
   * The timestamp `groups` were loaded for, in unix seconds. It trails the requested one while a
   * load is in flight, so the rows shown are always labelled and priced for their own day.
   */
  loadedAt: DeepReadonly<Ref<number | undefined>>;
  loading: DeepReadonly<Ref<boolean>>;
  /** The last load failed; the reason, for display. */
  error: DeepReadonly<Ref<string | undefined>>;
  /** Events need a first pass or an edit invalidated the calculated balances for this day. */
  processingRequired: DeepReadonly<Ref<boolean>>;
  /** History events are still syncing or post-processing before balances can settle. */
  syncing: ComputedRef<boolean>;
  /** A backend historical balance processing task or phase is currently active. */
  running: ComputedRef<boolean>;
  /** Either the backend flagged unprocessed events or history sync/processing is active. */
  needsProcessing: ComputedRef<boolean>;
  /** Completed calculation with no holdings on the requested day. */
  empty: ComputedRef<boolean>;
  /** Unprocessed events or active history work exist and no stored balances are available yet. */
  waitingForProcessing: ComputedRef<boolean>;
  /** Unprocessed events or active history work exist alongside stored balances. */
  provisional: ComputedRef<boolean>;
  refresh: () => Promise<void>;
}

/**
 * Loads every account's balances at a timestamp, grouped by asset.
 *
 * @remarks
 * Reloads when the timestamp changes, when history events are edited, when a history sync settles,
 * since new events can change any past balance, and when the backend finishes replaying events into
 * balances. A load that finishes after a newer one started is dropped, so a quick change of date
 * never shows the earlier date's balances.
 *
 * @param timestamp - unix seconds
 */
export function useHistoricalBalancesAt(timestamp: MaybeRefOrGetter<number>): UseHistoricalBalancesAtReturn {
  const loaded = shallowRef<HistoricalAssetGroup[]>([]);
  const loadedAt = shallowRef<number>();
  const loading = shallowRef<boolean>(false);
  const error = ref<string>();
  const processingRequired = shallowRef<boolean>(false);

  const {
    historicalBalanceProcessingCompleted,
    processingPhase,
    processingRunning,
  } = storeToRefs(useHistoricalBalanceProcessingStore());
  const { eventsVersion, postProcessing } = storeToRefs(useHistoryStore());
  const { processing: historySyncing } = useHistoryEventsStatus();
  const { activities } = useTaskOrchestrator();
  const { fetchHistoricalBalances } = useHistoricalBalancesApi();
  const { syncCompleted } = useSyncCompleted();

  let latestRequest = 0;

  /** Read-only without `readonly()`, whose deep type would make every `BigNumber` in a group unusable. */
  const groups = computed<HistoricalAssetGroup[]>(() => get(loaded));

  const syncing = computed<boolean>(() => get(historySyncing) || get(postProcessing));

  const running = computed<boolean>(() =>
    get(processingPhase) !== HistoricalBalanceProcessingPhase.COST_BASIS
    && (
      get(processingRunning)
      || get(processingPhase) !== undefined
      || get(activities).some(({ id, status }) => !isTerminalStatus(status) && id === historicalBalancesActivity.id())
    ),
  );

  const needsProcessing = computed<boolean>(() =>
    get(processingRequired) || get(syncing) || get(running),
  );

  const empty = computed<boolean>(() =>
    !get(loading) && !get(error) && get(loadedAt) !== undefined && !get(needsProcessing) && get(groups).length === 0,
  );

  const waitingForProcessing = computed<boolean>(() =>
    !get(error) && get(needsProcessing) && get(groups).length === 0,
  );

  const provisional = computed<boolean>(() =>
    !get(error) && get(needsProcessing) && get(groups).length > 0,
  );

  async function refresh(): Promise<void> {
    const request = ++latestRequest;
    const at = toValue(timestamp);
    set(loading, true);
    set(error, undefined);
    try {
      const response = await fetchHistoricalBalances(at);
      if (request !== latestRequest)
        return;
      set(loaded, groupByAsset(response.entries));
      set(loadedAt, at);
      set(processingRequired, response.processingRequired || response.stale === true);
    }
    catch (error_: unknown) {
      if (request !== latestRequest)
        return;
      logger.error(error_);
      set(loaded, []);
      set(loadedAt, at);
      set(processingRequired, false);
      set(error, error_ instanceof Error ? error_.message : String(error_));
    }
    finally {
      if (request === latestRequest)
        set(loading, false);
    }
  }

  watchImmediate(() => toValue(timestamp), refresh);
  watch(
    [eventsVersion, syncCompleted, historicalBalanceProcessingCompleted, syncing],
    ([nextEvents, nextSync, nextDone, nextSyncing], [prevEvents, prevSync, prevDone, prevSyncing]) => {
      if (nextEvents !== prevEvents || nextSync !== prevSync || nextDone !== prevDone || (!nextSyncing && prevSyncing))
        startPromise(refresh());
    },
  );
  watch(processingPhase, (phase, previous) => {
    if (phase === HistoricalBalanceProcessingPhase.COST_BASIS && previous !== HistoricalBalanceProcessingPhase.COST_BASIS)
      startPromise(refresh());
  });

  return {
    empty,
    error: readonly(error),
    groups,
    loadedAt: readonly(loadedAt),
    loading: readonly(loading),
    needsProcessing,
    processingRequired: readonly(processingRequired),
    provisional,
    refresh,
    running,
    syncing,
    waitingForProcessing,
  };
}
