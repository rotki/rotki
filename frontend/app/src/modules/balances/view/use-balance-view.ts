import { startPromise } from '@shared/utils';
import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { useCurrentHistoricalBalances } from '@/modules/balances/use-current-historical-balances';
import { useHistoricalSnapshotStore } from '@/modules/balances/use-historical-snapshot-store';
import { BALANCE_VIEW_QUERY, BalanceView } from '@/modules/balances/view/balance-view';
import { usePremium } from '@/modules/premium/use-premium';

interface UseBalanceViewReturn {
  /** Whether the user has premium access to the history view. */
  readonly available: ComputedRef<boolean>;
  /** The page shows history-derived balances. */
  readonly isHistory: ComputedRef<boolean>;
  /** Whether a processed balance snapshot is available, even after the last sale. */
  readonly historyReady: ComputedRef<boolean>;
  readonly view: ComputedRef<BalanceView>;
  readonly setView: (view: BalanceView) => Promise<void>;
}

/**
 * The balance view of the current page, read from and written to its route query.
 *
 * @remarks
 * A `view=history` query falls back to queried balances without premium access or processed
 * history. Premium users need the snapshot even in the queried view for comparisons.
 */
export function useBalanceView(): UseBalanceViewReturn {
  const route = useRoute();
  const router = useRouter();
  const premium = usePremium();
  const snapshot = useCurrentHistoricalBalances();

  const { hasData: historyReady } = storeToRefs(useHistoricalSnapshotStore());

  const available = computed<boolean>(() => get(premium));
  const isHistory = computed<boolean>(() =>
    get(available) && get(historyReady) && get(route).query[BALANCE_VIEW_QUERY] === BalanceView.HISTORY);
  const view = computed<BalanceView>(() => (get(isHistory) ? BalanceView.HISTORY : BalanceView.QUERIED));

  async function setView(next: BalanceView): Promise<void> {
    const query = { ...get(route).query };
    if (next === BalanceView.HISTORY)
      query[BALANCE_VIEW_QUERY] = BalanceView.HISTORY;
    else
      delete query[BALANCE_VIEW_QUERY];
    await router.replace({ query });
  }

  watch(available, (isAvailable) => {
    if (isAvailable)
      startPromise(snapshot.ensureLoaded());
  }, { immediate: true });

  return { available, historyReady, isHistory, setView, view };
}
