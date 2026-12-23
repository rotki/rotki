import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import NftFloorPriceLabel from '@/modules/balances/nft/NftFloorPriceLabel.vue';

describe('modules/balances/nft/NftFloorPriceLabel', () => {
  it('should name the price and explain where it comes from', () => {
    const wrapper = mount(NftFloorPriceLabel, {
      global: { stubs: { RuiTooltip: { template: '<div><slot name="activator" /><slot /></div>' } } },
    });

    expect(wrapper.text()).toContain('nft_balance_table.floor_price');
    expect(wrapper.text()).toContain('nft_balance_table.floor_price_hint');
  });
});
