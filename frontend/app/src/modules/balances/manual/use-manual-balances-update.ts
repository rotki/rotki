import type { ManualBalanceWithValue } from '@/modules/balances/types/manual-balances';
import { set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { useCollectionInfo } from '@/modules/assets/use-collection-info';
import { BalanceType } from '@/modules/balances/types/balances';
import { useBalancesStore } from '@/modules/balances/use-balances-store';
import { captureSession } from '@/modules/core/session/session-lifecycle';

interface UpdateManualBalancesOptions {
  /** Skips writing when the enclosing activity was cancelled while awaiting collection metadata. */
  readonly cancelled?: () => boolean;
}

interface UseManualBalancesUpdateReturn {
  /**
   * Resolves collection metadata for `balances`, then replaces the stored manual balances split
   * into assets and liabilities by their balance type.
   */
  updateBalances: (balances: ManualBalanceWithValue[], options?: UpdateManualBalancesOptions) => Promise<void>;
}

/** Monotonic counter so an older write parked on collection metadata cannot overwrite a newer one. */
let latestWrite = 0;

function splitManualBalances(balances: ManualBalanceWithValue[]): {
  assets: ManualBalanceWithValue[];
  liabilities: ManualBalanceWithValue[];
} {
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

  return { assets, liabilities };
}

/**
 * Writes the manual balances the backend returned into the balances store.
 */
export function useManualBalancesUpdate(): UseManualBalancesUpdateReturn {
  const { ensureCollectionInfo } = useCollectionInfo();
  const { manualBalances, manualLiabilities } = storeToRefs(useBalancesStore());

  async function updateBalances(
    balances: ManualBalanceWithValue[],
    options?: UpdateManualBalancesOptions,
  ): Promise<void> {
    if (options?.cancelled?.())
      return;

    const writeId = ++latestWrite;

    if (balances.length > 0) {
      const isSameSession = captureSession();
      await ensureCollectionInfo(balances.map(balance => balance.asset));

      if (!isSameSession() || options?.cancelled?.() || writeId !== latestWrite)
        return;
    }

    const { assets, liabilities } = splitManualBalances(balances);
    set(manualBalances, assets);
    set(manualLiabilities, liabilities);
  }

  return { updateBalances };
}
