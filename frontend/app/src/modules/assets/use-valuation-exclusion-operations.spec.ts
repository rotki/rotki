import { mockUseNotifications } from '@test/utils/mocks/notifications';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import { useValuationExclusionOperations } from '@/modules/assets/use-valuation-exclusion-operations';

const getValuationExcludedAssets = vi.fn<() => Promise<string[]>>();
const excludeFromValuation = vi.fn<(assets: string[]) => Promise<{ noAction: string[]; successful: string[] }>>();
const includeInValuation = vi.fn<(assets: string[]) => Promise<{ noAction: string[]; successful: string[] }>>();
const refreshPrice = vi.fn<(asset: string) => Promise<void>>();

vi.mock('@/modules/assets/api/use-asset-valuation-exclusion-api', () => ({
  useAssetValuationExclusionApi: (): Record<string, unknown> => ({ excludeFromValuation, getValuationExcludedAssets, includeInValuation }),
}));

vi.mock('@/modules/assets/prices/use-price-refresh', () => ({
  usePriceRefresh: (): Record<string, unknown> => ({ refreshPrice }),
}));

const { notifyFailure } = vi.hoisted(() => ({ notifyFailure: vi.fn() }));

vi.mock('@/modules/core/notifications/use-notifications', () => mockUseNotifications({ notifyFailure }));

describe('useValuationExclusionOperations', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    refreshPrice.mockResolvedValue(undefined);
  });

  it('should load the excluded assets into the store', async () => {
    getValuationExcludedAssets.mockResolvedValue(['NOTE', 'PRIME']);

    await useValuationExclusionOperations().fetchValuationExcludedAssets();

    expect(useAssetsStore().valuationExcludedAssets).toEqual(['NOTE', 'PRIME']);
    expect(notifyFailure).not.toHaveBeenCalled();
  });

  it('should tell the user when the excluded assets can not be loaded', async () => {
    getValuationExcludedAssets.mockRejectedValue(new Error('backend down'));

    await useValuationExclusionOperations().fetchValuationExcludedAssets();

    expect(notifyFailure).toHaveBeenCalledExactlyOnceWith(
      'valuation_exclusion.load_error.title',
      'valuation_exclusion.load_error.message::backend down',
    );
  });

  it('should exclude an asset and hide it from the balances', async () => {
    excludeFromValuation.mockResolvedValue({ noAction: [], successful: ['NOTE'] });

    await expect(useValuationExclusionOperations().excludeFromValuation('NOTE')).resolves.toEqual({ success: true });

    expect(excludeFromValuation).toHaveBeenCalledExactlyOnceWith(['NOTE']);
    expect(useAssetsStore().isAssetHiddenFromBalances('NOTE')).toBe(true);
  });

  it('should return the failure of an exclusion and leave the asset in the balances', async () => {
    excludeFromValuation.mockRejectedValue(new Error('Fiat assets can not be excluded from current valuation: EUR'));

    await expect(useValuationExclusionOperations().excludeFromValuation('EUR')).resolves.toEqual({
      message: 'Fiat assets can not be excluded from current valuation: EUR',
      success: false,
    });
    expect(useAssetsStore().valuationExcludedAssets).toEqual([]);
  });

  it('should include an asset again and price it afresh', async () => {
    useAssetsStore().valuationExcludedAssets = ['NOTE', 'PRIME'];
    includeInValuation.mockResolvedValue({ noAction: [], successful: ['NOTE'] });

    await expect(useValuationExclusionOperations().includeInValuation('NOTE')).resolves.toEqual({ success: true });

    expect(useAssetsStore().valuationExcludedAssets).toEqual(['PRIME']);
    expect(refreshPrice).toHaveBeenCalledExactlyOnceWith('NOTE');
  });

  it('should keep the asset excluded and not re-price it when including it fails', async () => {
    useAssetsStore().valuationExcludedAssets = ['NOTE'];
    includeInValuation.mockRejectedValue(new Error('backend down'));

    await expect(useValuationExclusionOperations().includeInValuation('NOTE')).resolves.toEqual({
      message: 'backend down',
      success: false,
    });
    expect(useAssetsStore().valuationExcludedAssets).toEqual(['NOTE']);
    expect(refreshPrice).not.toHaveBeenCalled();
  });
});
