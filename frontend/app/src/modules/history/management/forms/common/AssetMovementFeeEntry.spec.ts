import { createCustomPinia } from '@test/utils/create-pinia';
import { mount } from '@vue/test-utils';
import { setActivePinia } from 'pinia';
import { describe, expect, it } from 'vitest';
import AssetMovementFeeEntry from '@/modules/history/management/forms/common/AssetMovementFeeEntry.vue';
import AmountInput from '@/modules/shell/components/inputs/AmountInput.vue';

describe('forms/common/AssetMovementFeeEntry', () => {
  it('should mark the fee as sensitive', () => {
    const pinia = createCustomPinia();
    setActivePinia(pinia);

    const wrapper = mount(AssetMovementFeeEntry, {
      global: { plugins: [pinia], stubs: { AssetSelect: true } },
      props: {
        errorMessages: { fee: [], feeAsset: [] },
        fee: '0.05',
        feeAsset: 'ETH',
        hasFee: true,
      },
    });

    expect(wrapper.findComponent(AmountInput).props('sensitive')).toBe(true);
  });
});
