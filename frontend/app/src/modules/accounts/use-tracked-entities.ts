import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, type Ref } from 'vue';
import { useAccountLoadState } from '@/modules/accounts/use-account-load-state';
import { useBlockchainAccountsStore } from '@/modules/accounts/use-blockchain-accounts-store';
import { useConnectedExchangesStore } from '@/modules/balances/exchanges/use-connected-exchanges-store';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import { useBalancesStore } from '@/modules/balances/use-balances-store';
import { useBankConnectionsStore } from '@/modules/banks/use-bank-connections-store';

interface UseTrackedEntitiesReturn {
  /** the user has nothing in rotki to have a portfolio or a history from */
  tracksNothing: ComputedRef<boolean>;
  /** the sources have not all been read yet, so {@link tracksNothing} is not an answer */
  loading: Readonly<Ref<boolean>>;
}

/**
 * Whether the user tracks anything at all.
 *
 * Every source here can only ever *add* evidence that something is tracked, so the
 * answer is only trustworthy once every source has been read - before that an empty
 * store is indistinguishable from an empty portfolio. That is what `loading` is for.
 * The account gate alone is not enough: accounts are usually read before the manual
 * balances, exchanges and banks of the same load, so it waits on the cached load too.
 *
 * Validators are not special-cased: they are accounts under `eth2` like any other chain.
 */
export function useTrackedEntities(): UseTrackedEntitiesReturn {
  const { accounts } = storeToRefs(useBlockchainAccountsStore());
  const { connectedExchanges } = storeToRefs(useConnectedExchangesStore());
  const { manualBalances, manualLiabilities } = storeToRefs(useBalancesStore());
  const { connections: bankConnections } = storeToRefs(useBankConnectionsStore());
  const { ready } = useAccountLoadState();
  const { cachedLoadSettled } = storeToRefs(useBalanceRefreshState());

  const tracksNothing = computed<boolean>(() =>
    Object.values(get(accounts)).every(chainAccounts => chainAccounts.length === 0)
    && get(connectedExchanges).length === 0
    && get(bankConnections).length === 0
    && get(manualBalances).length === 0
    && get(manualLiabilities).length === 0,
  );

  const loading = computed<boolean>(() => !get(ready) || !get(cachedLoadSettled));

  return {
    loading,
    tracksNothing,
  };
}
