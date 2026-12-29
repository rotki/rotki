import type { CurrentHistoricalBalancesResponse, HistoricalBalanceEntry } from '@/modules/history/balances/types';
import { get, set } from '@vueuse/shared';
import { acceptHMRUpdate, defineStore } from 'pinia';
import { computed, type ComputedRef, type Ref, ref, type ShallowRef, shallowRef } from 'vue';

interface UseHistoricalSnapshotStoreReturn {
  snapshot: ShallowRef<CurrentHistoricalBalancesResponse | undefined>;
  entries: ComputedRef<HistoricalBalanceEntry[]>;
  loading: Ref<boolean>;
  error: Ref<string | undefined>;
  processingRequired: ComputedRef<boolean>;
  stale: ComputedRef<boolean>;
  loaded: ComputedRef<boolean>;
  /** An empty snapshot is meaningful only if the backend confirms processed history. */
  hasData: ComputedRef<boolean>;
  setSnapshot: (snapshot: CurrentHistoricalBalancesResponse) => void;
  setLoading: (loading: boolean) => void;
  setError: (error: string | undefined) => void;
}

/**
 * The current history-derived balances, as last fetched.
 *
 * @remarks
 * State-only and synchronous: `useCurrentHistoricalBalances` does the fetching. Which balances a page
 * shows is not stored here; it lives in the page's route query (see `useBalanceView`), so nothing
 * outside a page that opted in can be switched by it.
 */
export const useHistoricalSnapshotStore = defineStore('balances/historical-snapshot', (): UseHistoricalSnapshotStoreReturn => {
  const snapshot = shallowRef<CurrentHistoricalBalancesResponse>();
  const loading = ref<boolean>(false);
  const error = ref<string>();

  const entries = computed<HistoricalBalanceEntry[]>(() => get(snapshot)?.entries ?? []);
  const processingRequired = computed<boolean>(() => get(snapshot)?.processingRequired ?? false);
  const stale = computed<boolean>(() => get(snapshot)?.stale ?? false);
  const loaded = computed<boolean>(() => get(snapshot) !== undefined);
  const hasData = computed<boolean>(() => get(entries).length > 0 || get(snapshot)?.hasHistory === true);

  function setSnapshot(value: CurrentHistoricalBalancesResponse): void {
    set(snapshot, value);
  }

  function setLoading(value: boolean): void {
    set(loading, value);
  }

  function setError(value: string | undefined): void {
    set(error, value);
  }

  return {
    entries,
    error,
    hasData,
    loaded,
    loading,
    processingRequired,
    setError,
    setLoading,
    setSnapshot,
    snapshot,
    stale,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(useHistoricalSnapshotStore, import.meta.hot));
