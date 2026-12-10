import type { ManualBalanceWithValue } from '@/modules/balances/types/manual-balances';
import { set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { useCollectionInfo } from '@/modules/assets/use-collection-info';
import { BalanceType } from '@/modules/balances/types/balances';
import { useBalancesStore } from '@/modules/balances/use-balances-store';
import { captureSession } from '@/modules/core/session/session-lifecycle';

interface UseManualBalancesUpdateReturn {
  /**
   * Resolves collection metadata for `balances`, then replaces the stored manual balances split
   * into assets and liabilities by their balance type.
   */
  updateBalances: (balances: ManualBalanceWithValue[]) => Promise<void>;
}

/**
 * Writes the manual balances the backend returned into the balances store.
 */
export function useManualBalancesUpdate(): UseManualBalancesUpdateReturn {
  const { ensureCollectionInfo } = useCollectionInfo();
  const { manualBalances, manualLiabilities } = storeToRefs(useBalancesStore());

  async function updateBalances(balances: ManualBalanceWithValue[]): Promise<void> {
    if (balances.length > 0) {
      const isSameSession = captureSession();
      await ensureCollectionInfo(balances.map(balance => balance.asset));

      if (!isSameSession())
        return;
    }

    const assets: ManualBalanceWithValue[] = [];
    const liabilities: ManualBalanceWithValue[] = [];

    for (const balance of balances) {
      if (balance.balanceType === BalanceType.LIABILITY) {
        liabilities.push(balance);
      }
      else {
        assets.push(balance);
      }
    }

    set(manualBalances, assets);
    set(manualLiabilities, liabilities);
  }

  return { updateBalances };
}
