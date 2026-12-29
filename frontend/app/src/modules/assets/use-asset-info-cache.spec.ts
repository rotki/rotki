import type { AssetMap } from '@/modules/assets/types';
import { NotificationGroup, transformCase } from '@rotki/common';
import { get } from '@vueuse/shared';
import flushPromises from 'flush-promises';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { effectScope } from 'vue';
import { useAssetInfoApi } from '@/modules/assets/api/use-asset-info-api';

const { notify } = vi.hoisted(() => ({ notify: vi.fn() }));

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  useNotifications: (): { notify: typeof notify } => ({ notify }),
}));

/** Past the cache's soft `size` of 500 and well under its `maxSize` of 5000, so nothing is evicted. */
const DISTINCT_ASSETS = 504;

describe('modules/assets/use-asset-info-cache', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.resetModules();
    setActivePinia(createPinia());
    vi.mocked(useAssetInfoApi().assetMapping).mockReset();
    notify.mockReset();
  });

  it('should collapse repeated lookup failures into one notification', async () => {
    const cache = await getCache();
    vi.mocked(useAssetInfoApi().assetMapping).mockRejectedValue(new Error('offline'));
    const batch = Array.from({ length: 8 }, (_, i) => `ASSET_${i}`);

    await cache.getAssetMappingHandler(batch);
    await cache.getAssetMappingHandler(batch);

    expect(notify).toHaveBeenCalledTimes(2);
    const [first, second] = notify.mock.calls.map(([payload]) => payload);
    expect(first).toMatchObject({ group: NotificationGroup.ASSET_MAPPINGS, groupCount: 1 });
    expect(second).toMatchObject({ group: NotificationGroup.ASSET_MAPPINGS, groupCount: 2 });
    // the test i18n renders `key::params`: the plural count, then the first five identifiers and the rest as a count
    expect(second.message).toMatch(/^asset_mappings\.error\.message::2, /);
    expect(second.message).toContain('asset_mappings.error.identifiers_more::3, ASSET_0, ASSET_1, ASSET_2, ASSET_3, ASSET_4,');
    expect(second.message).not.toContain('ASSET_5');
  });

  async function getCache(): Promise<ReturnType<typeof import('./use-asset-info-cache').useAssetInfoCache>> {
    const { useAssetInfoCache } = await import('./use-asset-info-cache');
    return useAssetInfoCache();
  }

  it('should clear cached and unresolved owners of one NFT without touching other token IDs', async () => {
    const cache = await getCache();
    const first = '_nft_0x1234_7_0xaaa';
    const second = '_nft_0x1234_7_0xbbb';
    const unknown = '_nft_0x1234_7_0xccc';
    const other = '_nft_0x1234_70_0xaaa';
    const asset = { isCustomAsset: false, name: 'Old name' };
    const mapping = useAssetInfoApi().assetMapping;
    vi.mocked(mapping).mockResolvedValue({
      assetCollections: {},
      assets: Object.fromEntries([first, second, other].map(key => [transformCase(key, true), asset])),
    });
    for (const key of [first, second, unknown, other])
      cache.resolve(key);
    vi.advanceTimersByTime(200);
    await flushPromises();
    expect(cache.resolve(second)).toEqual(asset);

    cache.invalidateNftMetadata(first);
    expect(cache.resolve(first)).toBeNull();
    expect(cache.resolve(second)).toBeNull();
    expect(cache.resolve(other)).toEqual(asset);
    cache.resolve(unknown);
    vi.advanceTimersByTime(200);
    await flushPromises();
    expect(vi.mocked(mapping).mock.calls.at(-1)?.[0]).toEqual([first, second, unknown]);
  });

  it('should cache assets', async () => {
    const cache = await getCache();
    const key = 'KEY';
    const asset = {
      isCustomAsset: false,
      name: 'KEY Asset',
      symbol: 'KEY',
    };
    const mapping: AssetMap = {
      assetCollections: {},
      assets: { [key]: asset },
    };
    vi.mocked(useAssetInfoApi().assetMapping).mockResolvedValue(mapping);
    cache.resolve('KEY');
    cache.resolve('KEY');
    vi.advanceTimersByTime(2500);
    await flushPromises();
    expect(useAssetInfoApi().assetMapping).toHaveBeenCalledOnce();
    expect(cache.resolve('KEY')).toEqual(asset);
  });

  it('should retain cached assets after the composable is torn down and re-created', async () => {
    const { useAssetInfoCache } = await import('./use-asset-info-cache');
    const key = 'KEY';
    const asset = {
      isCustomAsset: false,
      name: 'KEY Asset',
      symbol: 'KEY',
    };
    vi.mocked(useAssetInfoApi().assetMapping).mockResolvedValue({
      assetCollections: {},
      assets: { [key]: asset },
    });

    const onlySubscriber = effectScope();
    let beforeTeardown!: ReturnType<typeof useAssetInfoCache>;
    onlySubscriber.run(() => {
      beforeTeardown = useAssetInfoCache();
    });
    beforeTeardown.resolve(key);
    vi.advanceTimersByTime(2500);
    await flushPromises();
    expect(beforeTeardown.resolve(key)).toEqual(asset);
    expect(useAssetInfoApi().assetMapping).toHaveBeenCalledOnce();

    onlySubscriber.stop();

    const laterSubscriber = effectScope();
    let afterTeardown!: ReturnType<typeof useAssetInfoCache>;
    laterSubscriber.run(() => {
      afterTeardown = useAssetInfoCache();
    });
    expect(afterTeardown).not.toBe(beforeTeardown);
    expect(get(afterTeardown.cache)[key]).toEqual(asset);
    expect(afterTeardown.resolve(key)).toEqual(asset);
    vi.advanceTimersByTime(2500);
    await flushPromises();
    expect(useAssetInfoApi().assetMapping).toHaveBeenCalledOnce();
    laterSubscriber.stop();
  });

  it('should not request failed assets twice unless they expire', async () => {
    const cache = await getCache();
    vi.mocked(useAssetInfoApi().assetMapping).mockResolvedValue({
      assetCollections: {},
      assets: {},
    });
    cache.resolve('KEY');
    cache.resolve('KEY');
    vi.advanceTimersToNextTimer();
    await flushPromises();
    expect(useAssetInfoApi().assetMapping).toHaveBeenCalledOnce();
    expect(cache.resolve('KEY')).toBeNull();
    vi.advanceTimersByTime(1000 * 60 * 11);
    cache.resolve('KEY');
    vi.advanceTimersToNextTimer();
    await flushPromises();
    expect(cache.resolve('KEY')).toBeNull();
    expect(useAssetInfoApi().assetMapping).toHaveBeenCalledTimes(2);
  });

  it('should only re-request asset if cache entry expires', async () => {
    const cache = await getCache();
    const key = 'KEY';
    const asset = {
      isCustomAsset: false,
      name: 'KEY Asset',
      symbol: 'KEY',
    };
    const mapping: AssetMap = {
      assetCollections: {},
      assets: { [key]: asset },
    };
    vi.mocked(useAssetInfoApi().assetMapping).mockResolvedValue(mapping);
    cache.resolve('KEY');
    vi.advanceTimersToNextTimer();
    await flushPromises();
    expect(useAssetInfoApi().assetMapping).toHaveBeenCalledOnce();
    expect(cache.resolve('KEY')).toEqual(asset);
    vi.advanceTimersByTime(1000 * 60 * 11);
    cache.resolve('KEY');
    vi.advanceTimersToNextTimer();
    await flushPromises();
    expect(useAssetInfoApi().assetMapping).toHaveBeenCalledTimes(2);
    expect(cache.resolve('KEY')).toEqual(asset);
  });

  it('should grow past the soft cap to fit the working set, evicting nothing below the ceiling', async () => {
    const cache = await getCache();
    vi.mocked(useAssetInfoApi().assetMapping).mockImplementation(async (identifier): Promise<AssetMap> => {
      const mapping: AssetMap = { assetCollections: {}, assets: {} };
      for (const id of identifier) {
        mapping.assets[id] = {
          isCustomAsset: false,
          name: `name ${id}`,
          symbol: id,
        };
      }
      return Promise.resolve(mapping);
    });

    cache.resolve(`AST-0`);
    vi.advanceTimersByTime(3000);
    await flushPromises();

    for (let i = 1; i < 50; i++) cache.resolve(`AST-${i}`);

    vi.advanceTimersByTime(4000);
    await flushPromises();

    cache.resolve(`AST-0`);
    vi.advanceTimersByTime(4000);
    await flushPromises();

    for (let i = 51; i <= DISTINCT_ASSETS; i++) cache.resolve(`AST-${i}`);

    vi.advanceTimersByTime(4000);
    await flushPromises();

    const entries = Object.entries(get(cache.cache));
    expect(entries).toHaveLength(DISTINCT_ASSETS);
    expect(entries.map(([id]) => id)).toContain('AST-0');
    expect(entries.map(([id]) => id)).toContain(`AST-${DISTINCT_ASSETS}`);
  });

  it('should not delete cache if the request after expiry hits any error', async () => {
    const cache = await getCache();
    const assetMapping = useAssetInfoApi().assetMapping;
    vi.mocked(assetMapping).mockImplementation(async (identifier): Promise<AssetMap> => {
      const mapping: AssetMap = { assetCollections: {}, assets: {} };
      for (const id of identifier) {
        mapping.assets[id] = {
          isCustomAsset: false,
          name: `name ${id}`,
          symbol: id,
        };
      }
      return Promise.resolve(mapping);
    });

    for (let i = 0; i < 50; i++) {
      cache.resolve(`AST-${i}`);
    }

    vi.advanceTimersByTime(4000);
    await flushPromises();

    const entries = Object.entries(get(cache.cache));
    expect(entries).toHaveLength(50);

    vi.advanceTimersByTime(600_000);
    await flushPromises();

    vi.mocked(assetMapping).mockRejectedValue(new Error('Network error'));

    for (let i = 0; i < 50; i++) {
      cache.resolve(`AST-${i}`);
    }

    vi.advanceTimersByTime(4000);
    await flushPromises();

    const secondPart = Object.entries(get(cache.cache));
    expect(secondPart).toHaveLength(50);
  });
});
