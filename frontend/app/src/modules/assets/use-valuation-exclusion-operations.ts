import type { ActionStatus } from '@/modules/core/common/action';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { useI18n } from 'vue-i18n';
import { useAssetValuationExclusionApi } from '@/modules/assets/api/use-asset-valuation-exclusion-api';
import { usePriceRefresh } from '@/modules/assets/prices/use-price-refresh';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { useNotifications } from '@/modules/core/notifications/use-notifications';

interface UseValuationExclusionOperationsReturn {
  fetchValuationExcludedAssets: () => Promise<void>;
  excludeFromValuation: (asset: string) => Promise<ActionStatus>;
  includeInValuation: (asset: string) => Promise<ActionStatus>;
}

/**
 * Excludes assets from current valuation and includes them again, keeping the store in step.
 *
 * @remarks
 * A change reports its failure back to the caller, which shows it where the user acted. Including an
 * asset again re-prices it: the price the app holds for it is the zero it got while excluded.
 */
export function useValuationExclusionOperations(): UseValuationExclusionOperationsReturn {
  const { t } = useI18n({ useScope: 'global' });
  const { notifyFailure } = useNotifications();
  const { excludeFromValuation: excludeAssets, getValuationExcludedAssets, includeInValuation: includeAssets } = useAssetValuationExclusionApi();
  const { valuationExcludedAssets } = storeToRefs(useAssetsStore());
  const { refreshPrice } = usePriceRefresh();

  async function fetchValuationExcludedAssets(): Promise<void> {
    try {
      set(valuationExcludedAssets, await getValuationExcludedAssets());
    }
    catch (error: unknown) {
      notifyFailure(
        t('valuation_exclusion.load_error.title'),
        t('valuation_exclusion.load_error.message', { error: getErrorMessage(error) }),
      );
    }
  }

  async function excludeFromValuation(asset: string): Promise<ActionStatus> {
    try {
      await excludeAssets([asset]);
      if (!get(valuationExcludedAssets).includes(asset))
        set(valuationExcludedAssets, [...get(valuationExcludedAssets), asset]);
      return { success: true };
    }
    catch (error: unknown) {
      return { message: getErrorMessage(error), success: false };
    }
  }

  async function includeInValuation(asset: string): Promise<ActionStatus> {
    try {
      await includeAssets([asset]);
    }
    catch (error: unknown) {
      return { message: getErrorMessage(error), success: false };
    }
    set(valuationExcludedAssets, get(valuationExcludedAssets).filter(excluded => excluded !== asset));
    await refreshPrice(asset);
    return { success: true };
  }

  return {
    excludeFromValuation,
    fetchValuationExcludedAssets,
    includeInValuation,
  };
}
