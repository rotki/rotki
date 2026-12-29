import type { Snapshot } from '@/modules/dashboard/snapshots';
import { bigNumberify } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import { useSnapshotStore } from '@/modules/dashboard/snapshots/use-snapshot-store';
import { useStatisticsStore } from '@/modules/statistics/use-statistics-store';

const nft = '_nft_0x524cAB2ec69124574082676e6F654a18df49A048_21';
const token = 'eip155:1/erc721:0x524cAB2ec69124574082676e6F654a18df49A048/21';

const mockDeleteSnapshot = vi.fn();
const mockGetSnapshotData = vi.fn();
const mockUpdateSnapshotData = vi.fn();

vi.mock('@/modules/settings/api/use-snapshot-api', () => ({
  useSnapshotApi: vi.fn(() => ({
    deleteSnapshot: mockDeleteSnapshot,
    getSnapshotData: mockGetSnapshotData,
    updateSnapshotData: mockUpdateSnapshotData,
  })),
}));

function snapshot(): Snapshot {
  return createMock<Snapshot>({ balancesSnapshot: [], locationDataSnapshot: [] });
}

describe('useSnapshotStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    mockGetSnapshotData.mockReset();
  });

  describe('fetchSnapshot', () => {
    it('should fetch and cache a snapshot on the first request', async () => {
      const data = snapshot();
      mockGetSnapshotData.mockResolvedValue(data);
      const store = useSnapshotStore();

      const result = await store.fetchSnapshot(1000);

      expect(result).toBe(data);
      expect(mockGetSnapshotData).toHaveBeenCalledOnce();
    });

    it('should return the cached snapshot without a second fetch', async () => {
      mockGetSnapshotData.mockResolvedValue(snapshot());
      const store = useSnapshotStore();

      await store.fetchSnapshot(1000);
      await store.fetchSnapshot(1000);

      expect(mockGetSnapshotData).toHaveBeenCalledOnce();
    });

    it('should drop cached token exclusions when an NFT is unignored', async () => {
      const assets = useAssetsStore();
      assets.addIgnoredAsset(nft);
      const store = useSnapshotStore();
      const visible: Snapshot = { balancesSnapshot: [], locationDataSnapshot: [] };
      mockGetSnapshotData.mockResolvedValueOnce({ ...visible, ignoredNftTokens: [token] }).mockResolvedValueOnce(visible);
      expect((await store.fetchSnapshot(1000)).ignoredNftTokens).toEqual([token]);

      assets.ignoredAssets = [];
      expect((await store.fetchSnapshot(1000)).ignoredNftTokens).toBeUndefined();
    });

    it('should discard a response that arrives after the NFT was unignored', async () => {
      const assets = useAssetsStore();
      assets.addIgnoredAsset(nft);
      const store = useSnapshotStore();
      const visible: Snapshot = { balancesSnapshot: [], locationDataSnapshot: [] };
      mockGetSnapshotData.mockResolvedValueOnce({
        ...visible,
        ignoredNftTokens: [token],
      }).mockResolvedValueOnce(visible);

      const pending = store.fetchSnapshot(1000);
      assets.ignoredAssets = [];

      expect(await pending).toBe(visible);
      expect(await store.fetchSnapshot(1000)).toBe(visible);
      expect(mockGetSnapshotData).toHaveBeenCalledTimes(2);
    });

    it('should refresh a shared token after the graph picks up a new owner', async () => {
      useAssetsStore().addIgnoredAsset(`${nft}_0x0000000000000000000000000000000000000001`);
      const stats = useStatisticsStore();
      stats.netValue = { data: [bigNumberify(200)], times: [1000] };
      const store = useSnapshotStore();
      const visible: Snapshot = { balancesSnapshot: [], locationDataSnapshot: [] };
      mockGetSnapshotData.mockResolvedValueOnce({
        ...visible,
        ignoredNftTokens: ['eip155:1/erc1155:0x524cAB2ec69124574082676e6F654a18df49A048/21'],
      }).mockResolvedValueOnce(visible);

      expect((await store.fetchSnapshot(1000)).ignoredNftTokens).toHaveLength(1);
      stats.netValue = { data: [bigNumberify(300)], times: [1000] };

      expect(await store.fetchSnapshot(1000)).toBe(visible);
    });

    it('should bypass the cache when refresh is requested', async () => {
      mockGetSnapshotData.mockResolvedValue(snapshot());
      const store = useSnapshotStore();

      await store.fetchSnapshot(1000);
      await store.fetchSnapshot(1000, true);

      expect(mockGetSnapshotData).toHaveBeenCalledTimes(2);
    });
  });

  describe('persist', () => {
    it('should cache the snapshot after a successful update', async () => {
      mockUpdateSnapshotData.mockResolvedValue(true);
      const store = useSnapshotStore();
      const data = snapshot();

      const success = await store.persist(1000, data);
      const fetched = await store.fetchSnapshot(1000);

      expect(success).toBe(true);
      expect(fetched).toBe(data);
      expect(mockGetSnapshotData).not.toHaveBeenCalled();
    });

    it('should not re-cache old exclusions when a save finishes after unignoring', async () => {
      const assets = useAssetsStore();
      assets.addIgnoredAsset(nft);
      const store = useSnapshotStore();
      const visible: Snapshot = { balancesSnapshot: [], locationDataSnapshot: [] };
      mockUpdateSnapshotData.mockResolvedValueOnce(true);
      mockGetSnapshotData.mockResolvedValueOnce(visible);

      const pending = store.persist(1000, {
        ...visible,
        ignoredNftTokens: [token],
      });
      assets.ignoredAssets = [];

      expect(await pending).toBe(true);
      expect(mockUpdateSnapshotData).toHaveBeenCalledWith(1000, visible);
      expect(await store.fetchSnapshot(1000)).toBe(visible);
    });

    it('should not cache the snapshot when the update fails', async () => {
      mockUpdateSnapshotData.mockResolvedValue(false);
      mockGetSnapshotData.mockResolvedValue(snapshot());
      const store = useSnapshotStore();

      const success = await store.persist(1000, snapshot());
      await store.fetchSnapshot(1000);

      expect(success).toBe(false);
      expect(mockGetSnapshotData).toHaveBeenCalledOnce();
    });
  });

  describe('remove', () => {
    it('should evict the snapshot from the cache after a successful delete', async () => {
      mockGetSnapshotData.mockResolvedValue(snapshot());
      mockDeleteSnapshot.mockResolvedValue(true);
      const store = useSnapshotStore();

      await store.fetchSnapshot(1000);
      const success = await store.remove(1000);
      await store.fetchSnapshot(1000);

      expect(success).toBe(true);
      expect(mockGetSnapshotData).toHaveBeenCalledTimes(2);
    });

    it('should keep the cache when the delete fails', async () => {
      mockGetSnapshotData.mockResolvedValue(snapshot());
      mockDeleteSnapshot.mockResolvedValue(false);
      const store = useSnapshotStore();

      await store.fetchSnapshot(1000);
      const success = await store.remove(1000);
      await store.fetchSnapshot(1000);

      expect(success).toBe(false);
      expect(mockGetSnapshotData).toHaveBeenCalledOnce();
    });
  });

  describe('invalidate', () => {
    it('should drop a single timestamp from the cache', async () => {
      mockGetSnapshotData.mockResolvedValue(snapshot());
      const store = useSnapshotStore();

      await store.fetchSnapshot(1000);
      store.invalidate(1000);
      await store.fetchSnapshot(1000);

      expect(mockGetSnapshotData).toHaveBeenCalledTimes(2);
    });

    it('should clear the entire cache when no timestamp is given', async () => {
      mockGetSnapshotData.mockResolvedValue(snapshot());
      const store = useSnapshotStore();

      await store.fetchSnapshot(1000);
      await store.fetchSnapshot(2000);
      store.invalidate();
      await store.fetchSnapshot(1000);
      await store.fetchSnapshot(2000);

      expect(mockGetSnapshotData).toHaveBeenCalledTimes(4);
    });
  });
});
