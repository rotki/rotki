import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { get, set } from '@vueuse/shared';
import { acceptHMRUpdate, defineStore } from 'pinia';
import { shallowRef } from 'vue';

/** A summary lists every asset of its period, so only the periods a user flips between are kept. */
const MAX_SNAPSHOTS = 8;

export interface PnlReportSnapshot {
  completedPasses: number;
  filter: PnlSummaryFilter;
  summary: PnlReportSummary;
}

function keyOf({ fromTimestamp, toTimestamp }: PnlSummaryFilter): string {
  return `${fromTimestamp ?? ''}-${toTimestamp ?? ''}`;
}

/**
 * The last report loaded for each period, so returning to the page or to a period shows its
 * numbers while the fresh ones load. Never a substitute for that load. Cleared on logout with
 * every other store.
 */
export const usePnlSnapshotsStore = defineStore('history/pnl-snapshots', () => {
  const snapshots = shallowRef<ReadonlyMap<string, PnlReportSnapshot>>(new Map());

  function findSnapshot(filter: PnlSummaryFilter): PnlReportSnapshot | undefined {
    return get(snapshots).get(keyOf(filter));
  }

  function saveSnapshot(snapshot: PnlReportSnapshot): void {
    const key = keyOf(snapshot.filter);
    const others = [...get(snapshots)].filter(([existing]) => existing !== key);
    set(snapshots, new Map([...others, [key, snapshot] as const].slice(-MAX_SNAPSHOTS)));
  }

  function removeSnapshot(filter: PnlSummaryFilter): void {
    const key = keyOf(filter);
    set(snapshots, new Map([...get(snapshots)].filter(([existing]) => existing !== key)));
  }

  return {
    findSnapshot,
    removeSnapshot,
    saveSnapshot,
    snapshots,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(usePnlSnapshotsStore, import.meta.hot));
