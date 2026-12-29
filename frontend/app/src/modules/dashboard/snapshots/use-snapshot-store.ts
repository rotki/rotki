import type { Snapshot } from '@/modules/dashboard/snapshots';
import { acceptHMRUpdate, defineStore, storeToRefs } from 'pinia';
import { watch } from 'vue';
import { isNft } from '@/modules/assets/nft-utils';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import { toSnapshotPayload } from '@/modules/dashboard/snapshots/utils/snapshot-math';
import { useSnapshotApi } from '@/modules/settings/api/use-snapshot-api';
import { useStatisticsStore } from '@/modules/statistics/use-statistics-store';

/**
 * Owns snapshot detail I/O for the Snapshot Manager: fetch (with a small
 * per-timestamp cache so prev/next navigation is instant), persist, and delete.
 * The list itself is sourced separately from the net-value series
 * (`use-snapshot-list`); this store backs the detail/editor page.
 */
export const useSnapshotStore = defineStore('snapshots', () => {
  const { deleteSnapshot, getSnapshotData, updateSnapshotData } = useSnapshotApi();
  const { ignoredAssets } = storeToRefs(useAssetsStore());
  const { netValue } = storeToRefs(useStatisticsStore());
  let exclusionRevision = 0;

  /**
   * Deliberately a plain map rather than reactive state: a caller is handed either a fresh fetch or
   * the cached value, and nothing renders off this directly.
   */
  const cache = new Map<number, Snapshot>();

  async function fetchSnapshot(timestamp: number, refresh = false): Promise<Snapshot> {
    const cached = cache.get(timestamp);
    if (!refresh && cached)
      return cached;

    const revision = exclusionRevision;
    const data = await getSnapshotData(timestamp);
    if (revision !== exclusionRevision)
      return fetchSnapshot(timestamp);

    cache.set(timestamp, data);
    return data;
  }

  async function persist(timestamp: number, snapshot: Snapshot): Promise<boolean> {
    const revision = exclusionRevision;
    const success = await updateSnapshotData(timestamp, toSnapshotPayload(snapshot));
    if (success && revision === exclusionRevision)
      cache.set(timestamp, snapshot);
    return success;
  }

  async function remove(timestamp: number): Promise<boolean> {
    const success = await deleteSnapshot({ timestamp });
    if (success)
      cache.delete(timestamp);
    return success;
  }

  function invalidate(timestamp?: number): void {
    if (timestamp === undefined)
      cache.clear();
    else
      cache.delete(timestamp);
  }

  // A new ERC1155 co-owner can change which tokens the graph excludes without an ignore edit.
  watch([ignoredAssets, netValue], ([ignored], [previous]) => {
    if (ignored !== previous || ignored.some(isNft)) {
      exclusionRevision++;
      invalidate();
    }
  }, { flush: 'sync' });

  return {
    fetchSnapshot,
    invalidate,
    persist,
    remove,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(useSnapshotStore, import.meta.hot));
