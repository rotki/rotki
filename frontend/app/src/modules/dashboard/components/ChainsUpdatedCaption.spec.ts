import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import ChainsUpdatedCaption from '@/modules/dashboard/components/ChainsUpdatedCaption.vue';

vi.mock('@/modules/balances/use-blockchain-balance-staleness', async () => {
  const { ref } = await import('vue');
  return {
    useBlockchainBalanceStaleness: vi.fn(() => ({ lastRefreshed: ref('2 minutes ago'), lastRefreshTimestamp: ref(1_700_000_000) })),
  };
});

const captionSelector = '[data-testid=dashboard-chains-updated]';

function createWrapper(): VueWrapper<InstanceType<typeof ChainsUpdatedCaption>> {
  return mount(ChainsUpdatedCaption, { global: { stubs: { RuiTooltip: { template: '<div><slot name="activator" /></div>' } } } });
}

describe('chainsUpdatedCaption', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should wait for the whole database read, while the oldest refresh is still moving', async () => {
    const wrapper = createWrapper();
    expect(wrapper.find(captionSelector).exists()).toBe(false);

    useBalanceRefreshState().settleCachedLoad();
    await nextTick();

    expect(wrapper.find(captionSelector).exists()).toBe(true);
  });
});
