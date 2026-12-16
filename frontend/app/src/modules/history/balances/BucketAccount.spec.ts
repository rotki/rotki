import type { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import { Blockchain } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import BucketAccount from '@/modules/history/balances/BucketAccount.vue';
import { useSettingsRepo } from '@/modules/settings/settings-repo';

const ADDRESS = '0x3Ba6eB0e4327B96aDe6D4f3b578724208a590CEF';

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): ReturnType<typeof useSupportedChains> => createMock<ReturnType<typeof useSupportedChains>>({
    matchChain: (location: string) => (location === 'ethereum' ? Blockchain.ETH : undefined),
  }),
}));

const stubs = { EnsAvatar: { props: ['address'], template: '<i class="avatar" :data-address="address" />' } };

function mountAccount(props: { account: string; location?: string }): VueWrapper {
  return mount(BucketAccount, { global: { stubs }, props });
}

describe('bucketAccount.vue', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should shorten an address on a chain', () => {
    expect(mountAccount({ account: ADDRESS, location: 'ethereum' }).text()).toContain('0x3Ba6...0CEF');
  });

  it.each(['ethereum', undefined])('should not leak the address anywhere when data is scrambled (location %s)', (location) => {
    useSettingsRepo().updateFrontend({ scrambleData: true, scrambleMultiplier: 7 });
    const html = mountAccount({ account: ADDRESS, location }).html();
    expect(html).toContain('0x');
    expect(html).not.toContain('0x3Ba6');
    expect(html).not.toContain('0CEF');
  });

  it('should show the whole name of an exchange account', () => {
    expect(mountAccount({ account: 'Coinbase Prime main', location: 'coinbaseprime' }).text()).toContain('Coinbase Prime main');
  });
});
