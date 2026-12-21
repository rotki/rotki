import { bigNumberify } from '@rotki/common';
import { createCustomPinia } from '@test/utils/create-pinia';
import { libraryDefaults } from '@test/utils/provide-defaults';
import { mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { computed, ref } from 'vue';
import NftDetails from '@/modules/balances/nft/NftDetails.vue';
import '@test/i18n';

vi.mock('@/modules/assets/use-asset-info-retrieval', () => ({
  useAssetInfoRetrieval: (): object => ({ useAssetInfo: () => ref({ collectionName: 'Coll', name: 'Item' }) }),
}));

vi.mock('@/modules/assets/use-asset-info-cache', () => ({
  useAssetInfoCache: (): object => ({ isPending: () => computed<boolean>(() => false) }),
}));

describe('nftDetails', () => {
  let wrapper: VueWrapper;

  afterEach(() => {
    wrapper.unmount();
  });

  it.each([
    { amount: '5', units: '×5' },
    { amount: '1', units: undefined },
    { amount: undefined, units: undefined },
  ])('should show $units next to the name for an amount of $amount', ({ amount, units }) => {
    wrapper = mount(NftDetails, {
      global: { plugins: [createCustomPinia()], provide: libraryDefaults, stubs: { AppImage: true, ConfirmPopover: true } },
      props: { amount: amount ? bigNumberify(amount) : undefined, identifier: '_nft_0x495f947276749Ce646f68AC8c248420045cb7b5e_1' },
    });

    const label = wrapper.find('[data-testid=nft-details-units]');
    expect(wrapper.text()).toContain('Item');
    expect(label.exists() ? label.text().replaceAll(/\s/g, '') : undefined).toBe(units);
  });
});
