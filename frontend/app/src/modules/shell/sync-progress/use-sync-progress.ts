import type { ComputedRef } from 'vue';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import { type HistoryEventsQueryData, HistoryEventsQueryStatus } from '@/modules/core/messaging/types';
import { useDecodingStatusStore } from '@/modules/history/use-decoding-status-store';
import { useEventsQueryStatusStore } from '@/modules/history/use-events-query-status-store';
import { useProtocolCacheStatusStore } from '@/modules/history/use-protocol-cache-status-store';
import { useTxQueryStatusStore } from '@/modules/history/use-tx-query-status-store';
import { useDisabledChains } from '@/modules/settings/general/disabled-chain-queries/use-disabled-chains';
import { ActivityKind, useTaskCenter } from '@/modules/task-center/use-task-center';
import {
  type ChainProgress,
  type DecodingProgress,
  type LocationProgress,
  LocationStatus,
  type ProtocolCacheProgress,
  SyncPhase,
  type SyncProgressState,
} from './types';
import { isChainSettled, settledAddresses, useChainProgress } from './use-chain-progress';
import { type SyncWarning, SyncWarningSource, useSyncWarningsStore } from './use-sync-warnings-store';

interface UseSyncProgressReturn {
  state: ComputedRef<SyncProgressState>;
  chains: ComputedRef<ChainProgress[]>;
  locations: ComputedRef<LocationProgress[]>;
  decoding: ComputedRef<DecodingProgress[]>;
  protocolCache: ComputedRef<ProtocolCacheProgress[]>;
  phase: ComputedRef<SyncPhase>;
  overallProgress: ComputedRef<number>;
  isActive: ComputedRef<boolean>;
  canDismiss: ComputedRef<boolean>;
  hasCancelled: ComputedRef<boolean>;
  hasCancelledChains: ComputedRef<boolean>;
  hasCancelledLocations: ComputedRef<boolean>;
  hasCancelledDecoding: ComputedRef<boolean>;
  hasCancelledProtocolCache: ComputedRef<boolean>;
  hasFailedChains: ComputedRef<boolean>;
  totalChains: ComputedRef<number>;
  completedChains: ComputedRef<number>;
  totalLocations: ComputedRef<number>;
  completedLocations: ComputedRef<number>;
  totalAccounts: ComputedRef<number>;
  uniqueAddresses: ComputedRef<number>;
  completedAccounts: ComputedRef<number>;
  warnings: ComputedRef<SyncWarning[]>;
  hasWarnings: ComputedRef<boolean>;
}

function mapLocationStatus(data: HistoryEventsQueryData): LocationProgress {
  let status: LocationProgress['status'];

  switch (data.status) {
    case HistoryEventsQueryStatus.CANCELLED:
      status = LocationStatus.CANCELLED;
      break;
    case HistoryEventsQueryStatus.QUERYING_EVENTS_FINISHED:
      status = LocationStatus.COMPLETE;
      break;
    case HistoryEventsQueryStatus.QUERYING_EVENTS_STARTED:
      status = LocationStatus.PENDING;
      break;
    case HistoryEventsQueryStatus.QUERYING_EVENTS_STATUS_UPDATE:
      status = LocationStatus.QUERYING;
      break;
  }

  return {
    eventType: data.eventType || undefined,
    location: data.location,
    name: data.name,
    status,
  };
}

/**
 * Weights for calculating overall sync progress.
 * Transactions have the highest weight (50%) as they're the most time-consuming operation.
 * Events (exchange history) have medium weight (30%) as they involve external API calls.
 * Decoding has the lowest weight (20%) as it's a local operation that's typically fast.
 */
const PROGRESS_WEIGHTS = {
  decoding: 0.2,
  events: 0.3,
  transactions: 0.5,
} as const;

/** Zero rather than NaN before the total is known. */
function completionRatio(completed: number, total: number): number {
  return total > 0 ? completed / total : 0;
}

/** A cancelled decode counts as finished, since nothing more will happen to it. */
function decodingRatio(items: { cancelled: boolean; progress: number }[]): number {
  if (items.length === 0)
    return 0;

  const total = items.reduce((sum, item) => sum + (item.cancelled ? 100 : item.progress), 0);
  return total / items.length / 100;
}

export function useSyncProgress(): UseSyncProgressReturn {
  const { t } = useI18n({ useScope: 'global' });
  const { getChainName } = useSupportedChains();
  const { isChainExcluded } = useDisabledChains();
  const txStore = useTxQueryStatusStore();
  const eventsStore = useEventsQueryStatusStore();
  const decodingStatusStore = useDecodingStatusStore();
  const protocolCacheStatusStore = useProtocolCacheStatusStore();
  const warningsStore = useSyncWarningsStore();
  const { useIsActive } = useTaskCenter();
  const historySyncActive = useIsActive(ActivityKind.HISTORY_SYNC);

  const { warnings: rawWarnings } = storeToRefs(warningsStore);

  const { queryStatus: txQueryStatus } = storeToRefs(txStore);
  const { queryStatus: eventsQueryStatus } = storeToRefs(eventsStore);
  // Use decodingSyncStatus for sync progress - it's not reset by fetchUndecodedTransactionsBreakdown
  const { decodingSyncStatus: rawDecodingStatus } = storeToRefs(decodingStatusStore);
  const { protocolCacheStatus: rawProtocolCacheStatus } = storeToRefs(protocolCacheStatusStore);

  const chains = useChainProgress(txQueryStatus);

  /**
   * A run that finished with a failed address is complete, but not clean.
   *
   * The header already renders a warning state (alert icon, warning colour, "Sync Complete with
   * warnings"), it simply had no way to hear about a failed chain: `SyncWarningSource` only carries
   * online-events warnings, so a run could report a plain green "Sync Complete" with three failed
   * addresses sitting in the notification drawer.
   */
  const failureWarnings = computed<SyncWarning[]>(() => get(chains)
    .filter(chain => chain.failed > 0)
    .map(chain => ({
      key: chain.chain,
      message: t('sync_progress.warnings.chain_failed', {
        chain: getChainName(chain.chain),
        count: chain.failed,
      }, chain.failed),
      source: SyncWarningSource.TRANSACTIONS,
    })));

  const warnings = computed<SyncWarning[]>(() => [...get(rawWarnings), ...get(failureWarnings)]);
  const hasWarnings = computed<boolean>(() => get(warnings).length > 0);

  const locations = computed<LocationProgress[]>(() => {
    const statusMap = get(eventsQueryStatus);
    return Object.values(statusMap)
      .map(data => mapLocationStatus(data))
      .sort((a, b) => {
        // Sort by: querying first, then pending, then cancelled, then complete
        const priority: Record<LocationProgress['status'], number> = {
          [LocationStatus.QUERYING]: 0,
          [LocationStatus.PENDING]: 1,
          [LocationStatus.CANCELLED]: 2,
          [LocationStatus.COMPLETE]: 3,
        };
        return priority[a.status] - priority[b.status];
      });
  });

  /**
   * Decoding and protocol cache are per-chain and, like the transaction status above, are reported
   * by the backend rather than derived from work we submitted. Excluding them here matters for more
   * than the row: decoding carries 20% of `overallProgress`, so a chain the user switched off would
   * otherwise keep a fifth of the bar from completing. Only chain-level rules apply - neither
   * message carries an address.
   */
  const decoding = computed<DecodingProgress[]>(() =>
    get(rawDecodingStatus)
      .filter(item => !isChainExcluded(item.chain))
      .map(item => ({
        cancelled: item.cancelled ?? false,
        chain: item.chain,
        processed: item.processed,
        progress: item.total > 0 ? Math.round((item.processed / item.total) * 100) : 0,
        total: item.total,
      })),
  );

  const protocolCache = computed<ProtocolCacheProgress[]>(() =>
    get(rawProtocolCacheStatus)
      .filter(item => !isChainExcluded(item.chain))
      .map(item => ({
        cancelled: item.cancelled ?? false,
        chain: item.chain,
        processed: item.processed,
        progress: item.total > 0 ? Math.round((item.processed / item.total) * 100) : 0,
        protocol: item.protocol,
        total: item.total,
      })),
  );

  const totalChains = computed<number>(() => get(chains).length);
  const completedChains = computed<number>(() =>
    get(chains).filter(chain => isChainSettled(chain)).length,
  );

  const totalLocations = computed<number>(() => get(locations).length);
  const completedLocations = computed<number>(() =>
    get(locations).filter(l => l.status === LocationStatus.COMPLETE || l.status === LocationStatus.CANCELLED).length,
  );

  const totalAccounts = computed<number>(() =>
    get(chains).reduce((sum, c) => sum + c.total, 0),
  );

  const uniqueAddresses = computed<number>(() => {
    const allAddresses = get(chains).flatMap(c => c.addresses.map(a => a.address.toLowerCase()));
    return new Set(allAddresses).size;
  });

  const completedAccounts = computed<number>(() =>
    get(chains).reduce((sum, chain) => sum + settledAddresses(chain), 0),
  );

  const hasTxActivity = computed<boolean>(() => get(totalAccounts) > 0);
  const hasEventsActivity = computed<boolean>(() => get(totalLocations) > 0);
  const hasDecodingActivity = computed<boolean>(() => get(decoding).length > 0);

  /** Only the running phases count, so the bar reflects the work actually in flight. */
  const calculatedProgress = computed<number>(() => {
    const running = [
      {
        active: get(hasTxActivity),
        progress: completionRatio(get(completedAccounts), get(totalAccounts)),
        weight: PROGRESS_WEIGHTS.transactions,
      },
      {
        active: get(hasEventsActivity),
        progress: completionRatio(get(completedLocations), get(totalLocations)),
        weight: PROGRESS_WEIGHTS.events,
      },
      {
        active: get(hasDecodingActivity),
        progress: decodingRatio(get(decoding)),
        weight: PROGRESS_WEIGHTS.decoding,
      },
    ].filter(phase => phase.active);

    const totalWeight = running.reduce((sum, phase) => sum + phase.weight, 0);
    if (totalWeight === 0)
      return 0;

    const weighted = running.reduce((sum, phase) => sum + phase.progress * phase.weight, 0);
    return Math.round((weighted / totalWeight) * 100);
  });

  // The websocket-backed counters above do not cover online-event children such as block
  // production. Keep the legacy bar short of completion while the history-sync umbrella still has
  // work in flight, so it cannot disagree with the task center about whether the refresh is done.
  const overallProgress = computed<number>(() => get(historySyncActive)
    ? Math.min(get(calculatedProgress), 99)
    : get(calculatedProgress));

  const isActive = computed<boolean>(() =>
    get(historySyncActive)
    || get(hasTxActivity)
    || get(hasEventsActivity)
    || get(hasDecodingActivity)
    || get(hasWarnings),
  );

  const phase = computed<SyncPhase>(() => {
    if (!get(isActive))
      return SyncPhase.IDLE;

    // The umbrella settles only after all of its children, including online events, have settled.
    if (get(historySyncActive))
      return SyncPhase.SYNCING;

    // Use count-based completion checks (same as header display)
    const chainsTotal = get(totalChains);
    const chainsCompleted = get(completedChains);
    const locationsTotal = get(totalLocations);
    const locationsCompleted = get(completedLocations);
    const decodingItems = get(decoding);

    const allChainsDone = chainsTotal === 0 || chainsCompleted === chainsTotal;
    const allLocationsDone = locationsTotal === 0 || locationsCompleted === locationsTotal;
    const allDecodingDone = decodingItems.every(d => d.processed >= d.total || d.cancelled);

    if (allChainsDone && allLocationsDone && allDecodingDone)
      return SyncPhase.COMPLETE;

    return SyncPhase.SYNCING;
  });

  const canDismiss = computed<boolean>(() => get(phase) === SyncPhase.COMPLETE);

  const hasCancelledChains = computed<boolean>(() => get(chains).some(c => c.cancelled > 0));
  const hasFailedChains = computed<boolean>(() => get(chains).some(c => c.failed > 0));
  const hasCancelledLocations = computed<boolean>(() => get(locations).some(l => l.status === LocationStatus.CANCELLED));
  const hasCancelledDecoding = computed<boolean>(() => get(decoding).some(d => d.cancelled));
  const hasCancelledProtocolCache = computed<boolean>(() => get(protocolCache).some(p => p.cancelled));

  const hasCancelled = computed<boolean>(() =>
    get(hasCancelledChains) || get(hasCancelledLocations) || get(hasCancelledDecoding) || get(hasCancelledProtocolCache),
  );

  const state = computed<SyncProgressState>(() => ({
    canDismiss: get(canDismiss),
    chains: get(chains),
    completedAccounts: get(completedAccounts),
    completedChains: get(completedChains),
    completedLocations: get(completedLocations),
    decoding: get(decoding),
    hasWarnings: get(hasWarnings),
    isActive: get(isActive),
    locations: get(locations),
    overallProgress: get(overallProgress),
    phase: get(phase),
    protocolCache: get(protocolCache),
    totalAccounts: get(totalAccounts),
    totalChains: get(totalChains),
    totalLocations: get(totalLocations),
  }));

  return {
    canDismiss,
    chains,
    completedAccounts,
    completedChains,
    completedLocations,
    decoding,
    hasCancelled,
    hasCancelledChains,
    hasCancelledDecoding,
    hasCancelledLocations,
    hasCancelledProtocolCache,
    hasFailedChains,
    hasWarnings,
    isActive,
    locations,
    overallProgress,
    phase,
    protocolCache,
    state,
    totalAccounts,
    totalChains,
    totalLocations,
    uniqueAddresses,
    warnings,
  };
}
