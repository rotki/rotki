import type { GalleryNft } from '@/modules/assets/nfts';
import { bigNumberify } from '@rotki/common';
import { mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, nextTick, ref } from 'vue';
import NftGalleryItem from '@/modules/balances/nft/NftGalleryItem.vue';

const { write, whitelisted } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return {
    write: vi.fn<(key: string, value: string[]) => Promise<{ success: boolean }>>(async () => Promise.resolve({ success: true })),
    whitelisted: ref<string[]>([]),
  };
});

vi.mock('@/modules/balances/nft/use-nft-image', async () => {
  const { computed, ref } = await import('vue');
  return {
    useNftImage: (): object => ({
      isVideo: ref<boolean>(false),
      renderedMedia: computed<string>(() => 'placeholder.svg'),
      shouldRender: computed<boolean>(() => false),
    }),
  };
});

vi.mock('@/modules/settings/use-setting', () => ({
  useSetting: (key: string): object => (key === 'nftMediaWhitelist' ? whitelisted : ref<string>('')),
}));

vi.mock('@/modules/settings/settings-writer', () => ({
  useSettingsWriter: (): object => ({ write }),
}));

/** Opens through its activator and renders its content only while open, as the real menu does. */
const RuiMenu = defineComponent({
  emits: ['update:modelValue'],
  props: ['modelValue'],
  template: `<div>
    <slot name="activator" :attrs="{ onClick: () => $emit('update:modelValue', true) }" />
    <div v-if="modelValue"><slot /></div>
  </div>`,
});

function createWrapper(blockedDomain: string | null = null, isFloorPrice: boolean = false): VueWrapper {
  return mount(NftGalleryItem, {
    global: {
      stubs: {
        AppImage: true,
        AssetAmountDisplay: true,
        ExternalLink: { template: '<div><slot /></div>' },
        FiatDisplay: true,
        IconLink: true,
        RuiMenu,
      },
    },
    props: {
      item: {
        address: '0x0000000000000000000000000000000000000001',
        backgroundColor: null,
        blockedDomain,
        collection: null,
        externalLink: undefined,
        imageUrl: 'https://cdn.example.com/nft/1.png',
        isFloorPrice,
        name: 'Punk',
        permalink: null,
        price: bigNumberify(1500),
        priceAsset: 'ETH',
        priceInAsset: bigNumberify(0.5),
        tokenIdentifier: '_nft_0x0000000000000000000000000000000000000002_1',
      } satisfies GalleryNft,
    },
  });
}

describe('modules/balances/nft/NftGalleryItem', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    set(whitelisted, []);
  });

  it('should ask beside the unlock button before allowing the media domain', async () => {
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=nft-allow-domain]').trigger('click');

    expect(wrapper.find('[data-testid=inline-confirm]').text()).toContain('general_settings.nft_setting.update_whitelist_confirmation.message');
    expect(write).not.toHaveBeenCalled();
  });

  it('should allow the media domain once the question is accepted', async () => {
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=nft-allow-domain]').trigger('click');
    await wrapper.find('[data-testid=inline-confirm-accept]').trigger('click');

    expect(write).toHaveBeenCalledExactlyOnceWith('nftMediaWhitelist', ['example.com']);
  });

  it('should ask for the server of the metadata before the one of the image', async () => {
    const wrapper = createWrapper('api.apes.example');

    await wrapper.find('[data-testid=nft-allow-domain]').trigger('click');
    await wrapper.find('[data-testid=inline-confirm-accept]').trigger('click');
    expect(write).toHaveBeenCalledExactlyOnceWith('nftMediaWhitelist', ['apes.example']);

    set(whitelisted, ['apes.example']);
    await nextTick();
    await wrapper.find('[data-testid=nft-allow-domain]').trigger('click');
    await wrapper.find('[data-testid=inline-confirm-accept]').trigger('click');
    expect(write).toHaveBeenLastCalledWith('nftMediaWhitelist', ['apes.example', 'example.com']);
  });

  it('should say when the price is the floor price of the collection', () => {
    expect(createWrapper().text()).not.toContain('nft_balance_table.floor_price');
    expect(createWrapper(null, true).text()).toContain('nft_balance_table.floor_price');
  });

  it('should leave the whitelist alone when the question is cancelled', async () => {
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=nft-allow-domain]').trigger('click');
    await wrapper.find('[data-testid=inline-confirm-cancel]').trigger('click');

    expect(write).not.toHaveBeenCalled();
    expect(wrapper.find('[data-testid=inline-confirm]').exists()).toBe(false);
  });
});
