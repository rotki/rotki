import { flushPromises } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useAssetListsLoader } from '@/modules/assets/use-asset-lists-loader';

const fetchIgnoredAssets = vi.fn<() => Promise<void>>();
const fetchWhitelistedAssets = vi.fn<() => Promise<void>>();
const fetchValuationExcludedAssets = vi.fn<() => Promise<void>>();

vi.mock('@/modules/assets/use-ignored-asset-operations', () => ({
  useIgnoredAssetOperations: (): Record<string, unknown> => ({ fetchIgnoredAssets }),
}));

vi.mock('@/modules/assets/use-whitelisted-asset-operations', () => ({
  useWhitelistedAssetOperations: (): Record<string, unknown> => ({ fetchWhitelistedAssets }),
}));

vi.mock('@/modules/assets/use-valuation-exclusion-operations', () => ({
  useValuationExclusionOperations: (): Record<string, unknown> => ({ fetchValuationExcludedAssets }),
}));

describe('useAssetListsLoader', () => {
  beforeEach(() => {
    fetchIgnoredAssets.mockReset().mockResolvedValue(undefined);
    fetchWhitelistedAssets.mockReset().mockResolvedValue(undefined);
    fetchValuationExcludedAssets.mockReset().mockResolvedValue(undefined);
  });

  it('should settle only once every list has arrived', async () => {
    let resolveExcluded: () => void = (): void => {};
    fetchValuationExcludedAssets.mockReturnValue(new Promise<void>((resolve) => {
      resolveExcluded = resolve;
    }));
    const settled = vi.fn<() => void>();

    useAssetListsLoader().fetchAssetLists().then(settled, settled);
    await flushPromises();

    expect(fetchIgnoredAssets).toHaveBeenCalledOnce();
    expect(fetchWhitelistedAssets).toHaveBeenCalledOnce();
    expect(settled).not.toHaveBeenCalled();

    resolveExcluded();
    await flushPromises();

    expect(settled).toHaveBeenCalledOnce();
  });

  it('should settle even when a list fails to load', async () => {
    fetchIgnoredAssets.mockRejectedValue(new Error('backend down'));

    await expect(useAssetListsLoader().fetchAssetLists()).resolves.toBeUndefined();
    expect(fetchValuationExcludedAssets).toHaveBeenCalledOnce();
  });
});
