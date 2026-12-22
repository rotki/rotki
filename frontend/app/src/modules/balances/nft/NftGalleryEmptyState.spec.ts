import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import NftGalleryEmptyState from '@/modules/balances/nft/NftGalleryEmptyState.vue';

function createWrapper(error: string = ''): VueWrapper {
  return mount(NftGalleryEmptyState, {
    global: {
      stubs: {
        FullSizeContent: { template: '<div><slot /></div>' },
        RouterLink: { props: ['to'], template: '<a :data-to="JSON.stringify(to)"><slot /></a>' },
      },
    },
    props: { error },
  });
}

describe('modules/balances/nft/NftGalleryEmptyState', () => {
  it('should send the user to the history and to the EVM accounts to find NFTs', () => {
    const wrapper = createWrapper();

    expect(wrapper.find('h2').text()).toBe('nft_gallery.empty_title');
    const links = wrapper.findAll('a').map(link => JSON.parse(link.attributes('data-to') ?? '{}'));
    expect(links).toEqual([
      { name: '/history/' },
      { name: '/accounts/evm/[[tab]]', params: { tab: 'accounts' } },
    ]);
  });

  it('should show the error without the actions when loading failed', () => {
    const wrapper = createWrapper('backend down');

    expect(wrapper.find('h2').text()).toBe('nft_gallery.error_title');
    expect(wrapper.text()).toContain('backend down');
    expect(wrapper.find('a').exists()).toBe(false);
  });
});
