import type { NftPriceSource } from '@/modules/assets/nfts';
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import NftPriceSourceLabel from '@/modules/balances/nft/NftPriceSourceLabel.vue';

describe('modules/balances/nft/NftPriceSourceLabel', () => {
  it.each<[NftPriceSource, string]>([
    ['floor', 'floor'],
    ['opensea', 'opensea'],
    ['opensea_floor', 'opensea_floor'],
    ['opensea_last_sale', 'opensea_last_sale'],
  ])('should name a price of %s and explain where it comes from', (source, key) => {
    const wrapper = mount(NftPriceSourceLabel, {
      props: { source },
      global: { stubs: { RuiTooltip: { template: '<div><slot name="activator" /><slot /></div>' } } },
    });

    expect(wrapper.text()).toContain(`nft_balance_table.price_source.${key}`);
    expect(wrapper.text()).toContain(`nft_balance_table.price_source.${key}_hint`);
  });
});
