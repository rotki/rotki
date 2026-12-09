import type { BlockchainAccount } from '@/modules/accounts/blockchain-accounts';
import type { Exchange } from '@/modules/balances/types/exchanges';
import type { ManualBalanceWithValue } from '@/modules/balances/types/manual-balances';
import type { BankConnection } from '@/modules/banks/types';
import { createMock } from '@test/utils/create-mock';
import { createCustomPinia } from '@test/utils/create-pinia';
import { get, set } from '@vueuse/shared';
import { setActivePinia, storeToRefs } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ref } from 'vue';
import { useBlockchainAccountsStore } from '@/modules/accounts/use-blockchain-accounts-store';
import { useTrackedEntities } from '@/modules/accounts/use-tracked-entities';
import { useConnectedExchangesStore } from '@/modules/balances/exchanges/use-connected-exchanges-store';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import { useBalancesStore } from '@/modules/balances/use-balances-store';
import { useBankConnectionsStore } from '@/modules/banks/use-bank-connections-store';

const state = {
  ready: ref(true),
};

vi.mock('@/modules/accounts/use-account-load-state', () => ({
  useAccountLoadState: (): object => ({ ready: state.ready }),
}));

describe('modules/accounts/useTrackedEntities', () => {
  beforeEach(() => {
    setActivePinia(createCustomPinia());
    set(state.ready, true);
    useBalanceRefreshState().settleCachedLoad();
  });

  it('should report nothing tracked on an empty session', () => {
    const { loading, tracksNothing } = useTrackedEntities();

    expect(get(tracksNothing)).toBe(true);
    expect(get(loading)).toBe(false);
  });

  it('should count an account on any chain, not just an EVM one', () => {
    const { updateAccounts } = useBlockchainAccountsStore();
    const { tracksNothing } = useTrackedEntities();

    updateAccounts('btc', [createMock<BlockchainAccount>()]);

    expect(get(tracksNothing)).toBe(false);
  });

  it('should not count a chain that was read and came back empty', () => {
    const { updateAccounts } = useBlockchainAccountsStore();
    const { tracksNothing } = useTrackedEntities();

    updateAccounts('eth', []);

    expect(get(tracksNothing)).toBe(true);
  });

  it('should count a connected exchange on its own', () => {
    const { setConnectedExchanges } = useConnectedExchangesStore();
    const { tracksNothing } = useTrackedEntities();

    setConnectedExchanges([createMock<Exchange>()]);

    expect(get(tracksNothing)).toBe(false);
  });

  it('should count a bank connection on its own', () => {
    const { setConnections } = useBankConnectionsStore();
    const { tracksNothing } = useTrackedEntities();

    setConnections([createMock<BankConnection>()]);

    expect(get(tracksNothing)).toBe(false);
  });

  it('should count a manual balance or liability on its own', () => {
    const { manualBalances, manualLiabilities } = storeToRefs(useBalancesStore());
    const { tracksNothing } = useTrackedEntities();

    set(manualBalances, [createMock<ManualBalanceWithValue>()]);
    expect(get(tracksNothing)).toBe(false);

    set(manualBalances, []);
    set(manualLiabilities, [createMock<ManualBalanceWithValue>()]);
    expect(get(tracksNothing)).toBe(false);
  });

  it('should report loading until the accounts have been read', () => {
    set(state.ready, false);

    const { loading, tracksNothing } = useTrackedEntities();

    // the answer is still "nothing", it just cannot be trusted yet
    expect(get(tracksNothing)).toBe(true);
    expect(get(loading)).toBe(true);

    set(state.ready, true);

    expect(get(loading)).toBe(false);
  });

  it('should report loading while manual, exchange and bank balances are still being read', () => {
    useBalanceRefreshState().reset();

    const { loading, tracksNothing } = useTrackedEntities();

    // accounts are in, but an empty manual balance store may only mean "not read yet"
    expect(get(tracksNothing)).toBe(true);
    expect(get(loading)).toBe(true);

    useBalanceRefreshState().settleCachedLoad();

    expect(get(loading)).toBe(false);
  });
});
