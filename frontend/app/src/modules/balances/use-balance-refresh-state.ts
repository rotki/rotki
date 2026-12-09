import { get, set } from '@vueuse/shared';
import { acceptHMRUpdate, defineStore } from 'pinia';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, ref, toValue } from 'vue';

function addChain(chains: Ref<Set<string>>, chain: string): void {
  const current = get(chains);
  if (current.has(chain))
    return;
  const next = new Set(current);
  next.add(chain);
  set(chains, next);
}

function removeChain(chains: Ref<Set<string>>, chain: string): void {
  const current = get(chains);
  if (!current.has(chain))
    return;
  const next = new Set(current);
  next.delete(chain);
  set(chains, next);
}

/**
 * Which chains have balance work in flight: `refreshingChains` for the network query,
 * `hydratingChains` for the read from the user's own database.
 *
 * @remarks
 * Kept apart because a row's refresh spinner belongs to the first, while "nothing to show yet"
 * belongs to both. Read them through `useBalancesLoading` rather than from here.
 *
 * `firstLoadSettled` is the session-wide latch for the login load: it flips once that load's chain
 * and price refreshes have settled, or at once for a restored session that fetches nothing, and
 * stays set until logout. Readers that would misreport a half-loaded state wait on it.
 *
 * `cachedLoadSettled` is the earlier latch of the same load: it flips once every source has been
 * read from the database (manual balances, accounts, exchanges, banks), before any network query.
 * Until then an empty store says nothing about the portfolio, so "nothing tracked" and a zero total
 * wait on it. Accounts alone are not enough: they usually land before manual and exchange balances.
 *
 * `cachedLoadComplete` is decided once, as that latch flips: whether the database already held
 * balances for every chain with accounts. Only then is the cached total the whole portfolio at its
 * last known value, worth showing before the network query; otherwise it is a fraction that jumps.
 */
export const useBalanceRefreshState = defineStore('balances/refresh-state', () => {
  const refreshingChains = ref<Set<string>>(new Set());
  const hydratingChains = ref<Set<string>>(new Set());
  const firstLoadSettled = ref<boolean>(false);
  const cachedLoadSettled = ref<boolean>(false);
  const cachedLoadComplete = ref<boolean>(false);
  const appliedNetworkResults = new Map<string, number>();

  /**
   * How many network results have been applied to this chain's balances this session.
   *
   * @remarks
   * Not reactive, because only the cached-read guard in `useBalanceProcessingService` compares it.
   * A count that moved while a cached read was in flight means that read began before the network
   * result landed, which timestamps cannot tell: see `isStale`.
   */
  const networkResultCount = (chain: string): number => appliedNetworkResults.get(chain) ?? 0;

  const markNetworkResultApplied = (chain: string): void => {
    appliedNetworkResults.set(chain, networkResultCount(chain) + 1);
  };
  const refreshCounts = new Map<string, number>();

  const start = (chain: string): void => {
    refreshCounts.set(chain, (refreshCounts.get(chain) ?? 0) + 1);
    addChain(refreshingChains, chain);
  };

  /** A chain stays refreshing until the last of its overlapping queries stops. */
  const stop = (chain: string): void => {
    const remaining = (refreshCounts.get(chain) ?? 0) - 1;
    if (remaining > 0) {
      refreshCounts.set(chain, remaining);
      return;
    }
    refreshCounts.delete(chain);
    removeChain(refreshingChains, chain);
  };

  const startHydration = (chain: string): void => {
    addChain(hydratingChains, chain);
  };

  const stopHydration = (chain: string): void => {
    removeChain(hydratingChains, chain);
  };

  const isRefreshing = computed<boolean>(() => get(refreshingChains).size > 0);

  const isHydrating = computed<boolean>(() => get(hydratingChains).size > 0);

  /** Either layer. The read for "is this chain doing anything at all with its balances". */
  const busyChains = computed<Set<string>>(() => new Set([...get(refreshingChains), ...get(hydratingChains)]));

  const useIsRefreshing = (chain: MaybeRefOrGetter<string>): ComputedRef<boolean> =>
    computed<boolean>(() => get(refreshingChains).has(toValue(chain)));

  const useIsHydrating = (chain: MaybeRefOrGetter<string>): ComputedRef<boolean> =>
    computed<boolean>(() => get(hydratingChains).has(toValue(chain)));

  const settleFirstLoad = (): void => {
    set(firstLoadSettled, true);
  };

  /** @param complete - Whether every chain with accounts had cached balances. */
  const settleCachedLoad = (complete = false): void => {
    set(cachedLoadComplete, complete);
    set(cachedLoadSettled, true);
  };

  const reset = (): void => {
    appliedNetworkResults.clear();
    refreshCounts.clear();
    set(refreshingChains, new Set());
    set(hydratingChains, new Set());
    set(firstLoadSettled, false);
    set(cachedLoadSettled, false);
    set(cachedLoadComplete, false);
  };

  return {
    busyChains,
    cachedLoadComplete,
    cachedLoadSettled,
    firstLoadSettled,
    hydratingChains,
    isHydrating,
    isRefreshing,
    markNetworkResultApplied,
    networkResultCount,
    refreshingChains,
    reset,
    settleCachedLoad,
    settleFirstLoad,
    start,
    startHydration,
    stop,
    stopHydration,
    useIsHydrating,
    useIsRefreshing,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(useBalanceRefreshState, import.meta.hot));
