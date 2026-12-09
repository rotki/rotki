import { get } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import { useNetWorthLoading } from '@/modules/dashboard/use-net-worth-loading';

describe('useNetWorthLoading', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should start closed, before any balance work has been submitted', () => {
    expect(get(useNetWorthLoading())).toBe(true);
  });

  it('should stay closed once the database read is done but the network query is not', () => {
    const netWorthLoading = useNetWorthLoading();

    // chains without cached balances add nothing here, so the total is still partial
    useBalanceRefreshState().settleCachedLoad();

    expect(get(netWorthLoading)).toBe(true);
  });

  it('should open when the first load settles', () => {
    const netWorthLoading = useNetWorthLoading();

    useBalanceRefreshState().settleFirstLoad();

    expect(get(netWorthLoading)).toBe(false);
  });

  it('should stay open across a later refresh', () => {
    const state = useBalanceRefreshState();
    state.settleFirstLoad();
    const netWorthLoading = useNetWorthLoading();

    state.start('eth');

    expect(get(netWorthLoading)).toBe(false);
  });

  it('should close again for the next session after logout', () => {
    const state = useBalanceRefreshState();
    state.settleFirstLoad();
    const netWorthLoading = useNetWorthLoading();

    state.reset();

    expect(get(netWorthLoading)).toBe(true);
  });
});
