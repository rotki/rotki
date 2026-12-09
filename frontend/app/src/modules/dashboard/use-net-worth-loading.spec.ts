import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, nextTick, ref } from 'vue';
import { useBalancesLoading } from '@/modules/balances/use-balance-loading';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import { useBalanceStatus } from '@/modules/balances/use-balance-status';
import { useNetWorthLoading } from '@/modules/dashboard/use-net-worth-loading';

vi.mock('@/modules/balances/use-balance-loading', () => ({ useBalancesLoading: vi.fn() }));

vi.mock('@/modules/balances/use-balance-status', () => ({ useBalanceStatus: vi.fn() }));

describe('useNetWorthLoading', () => {
  const loading = ref<boolean>(false);
  const cached = ref<boolean>(false);

  beforeEach(() => {
    setActivePinia(createPinia());
    set(loading, false);
    set(cached, false);
    useBalanceRefreshState().settleCachedLoad();

    vi.mocked(useBalancesLoading).mockReturnValue({
      loadingBalances: computed<boolean>(() => get(loading)),
      loadingBalancesAndDetection: computed<boolean>(() => get(loading)),
      loadingBlockchainBalances: computed<boolean>(() => get(loading)),
    });

    vi.mocked(useBalanceStatus).mockReturnValue({
      hasCachedData: computed<boolean>(() => get(cached)),
      isInitialLoading: computed<boolean>(() => get(loading) && !get(cached)),
      isRefreshing: computed<boolean>(() => get(loading)),
    });
  });

  it('should start closed, before any balance work has been submitted', () => {
    expect(get(useNetWorthLoading())).toBe(true);
  });

  it('should stay closed while a chain has landed but the load runs on', async () => {
    set(loading, true);
    const netWorthLoading = useNetWorthLoading();
    expect(get(netWorthLoading)).toBe(true);

    set(cached, true);
    await nextTick();

    expect(get(netWorthLoading)).toBe(true);
  });

  it('should open when the first load settles', async () => {
    set(loading, true);
    set(cached, true);
    const netWorthLoading = useNetWorthLoading();
    expect(get(netWorthLoading)).toBe(true);

    set(loading, false);
    await nextTick();

    expect(get(netWorthLoading)).toBe(false);
  });

  it('should stay closed until manual, exchange and bank balances have been read', async () => {
    useBalanceRefreshState().reset();
    set(cached, true);
    const netWorthLoading = useNetWorthLoading();

    // the chains are done, but a total without the manual balances would read as 0
    expect(get(netWorthLoading)).toBe(true);

    useBalanceRefreshState().settleCachedLoad();
    await nextTick();

    expect(get(netWorthLoading)).toBe(false);
  });

  it('should stay open across a later refresh', async () => {
    set(cached, true);
    const netWorthLoading = useNetWorthLoading();
    expect(get(netWorthLoading)).toBe(false);

    set(loading, true);
    await nextTick();

    expect(get(netWorthLoading)).toBe(false);
  });
});
