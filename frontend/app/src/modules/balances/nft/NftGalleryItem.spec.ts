import type { GalleryNft } from '@/modules/assets/nfts';
import type { ActivityContext, NativeActivitySpec, RunBackendTask, TaskOutcome } from '@/modules/task-center/use-native-task';
import { bigNumberify } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, nextTick, ref } from 'vue';
import NftGalleryItem from '@/modules/balances/nft/NftGalleryItem.vue';
import { TaskFailed } from '@/modules/core/tasks/task-result';

const { invalidateNftMetadata, retryNftMetadata, runTask } = vi.hoisted(() => ({
  invalidateNftMetadata: vi.fn<(identifier: string) => void>(),
  retryNftMetadata: vi.fn<(identifier: string) => Promise<{ taskId: number }>>(),
  runTask: vi.fn<RunBackendTask>(),
}));

vi.mock('@/modules/assets/use-asset-info-cache', () => ({
  useAssetInfoCache: (): object => ({ invalidateNftMetadata }),
}));

vi.mock('@/modules/assets/api/use-assets-api', () => ({
  useAssetsApi: (): object => ({ retryNftMetadata }),
}));

vi.mock('@/modules/task-center/use-native-task', () => ({
  useNativeTask: (): object => ({
    submitTask: async (spec: NativeActivitySpec<string>): Promise<TaskOutcome<string>> => spec.run(createMock<ActivityContext>({ runTask })),
  }),
}));

const { write, whitelisted, scrambleData, shouldShowAmount } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return {
    write: vi.fn<(key: string, value: string[]) => Promise<{ success: boolean }>>(async () => Promise.resolve({ success: true })),
    whitelisted: ref<string[]>([]),
    scrambleData: ref<boolean>(false),
    shouldShowAmount: ref<boolean>(true),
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
  useSetting: (key: string): object => {
    const settings: Record<string, object> = {
      nftMediaWhitelist: whitelisted,
      scrambleData,
      scrambleMultiplier: ref<number>(2),
      shouldShowAmount,
    };
    return settings[key] ?? ref<string>('');
  },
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

function createWrapper(blockedDomain: string | null = null, overrides: Partial<GalleryNft> = {}): VueWrapper {
  return mount(NftGalleryItem, {
    global: {
      stubs: {
        AppImage: true,
        RuiTooltip: { template: '<div><slot name="activator" /></div>' },
        AssetAmountDisplay: true,
        ExternalLink: { template: '<a><slot /></a>' },
        FiatDisplay: true,
        IconLink: true,
        RuiMenu,
      },
    },
    props: {
      item: {
        address: '0x0000000000000000000000000000000000000001',
        amount: bigNumberify(1),
        backgroundColor: null,
        blockedDomain,
        collection: { address: '0x0000000000000000000000000000000000000002', name: 'Punks' },
        externalLink: undefined,
        imageUrl: 'https://cdn.example.com/nft/1.png',
        priceSource: null,
        name: 'Punk',
        permalink: null,
        price: bigNumberify(1500),
        priceAsset: 'ETH',
        priceInAsset: bigNumberify(0.5),
        tokenIdentifier: '_nft_0x0000000000000000000000000000000000000002_1',
        value: bigNumberify(1500),
        ...overrides,
      } satisfies GalleryNft,
    },
  });
}

describe('modules/balances/nft/NftGalleryItem', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    set(whitelisted, []);
    set(scrambleData, false);
    set(shouldShowAmount, true);
  });

  it.each(['failed', 'missing'] as const)('should retry only the selected %s NFT and refresh after success', async (metadataStatus) => {
    const wrapper = createWrapper(null, { metadataStatus, tokenIdentifier: '_nft_selected' });
    const button = wrapper.get('[data-testid=nft-retry-metadata]');
    let resolve!: (value: { taskId: number }) => void;
    retryNftMetadata.mockReturnValueOnce(new Promise((done) => {
      resolve = done;
    }));
    runTask.mockImplementationOnce(async (start) => {
      await start();
      return ok('fetched');
    });
    await button.trigger('click');
    expect(button.attributes('disabled')).toBeDefined();
    expect(retryNftMetadata).toHaveBeenCalledExactlyOnceWith('_nft_selected');
    resolve({ taskId: 1 });
    await flushPromises();
    expect(invalidateNftMetadata).toHaveBeenCalledExactlyOnceWith('_nft_selected');
    expect(wrapper.emitted('metadata-updated')).toEqual([[]]);
  });

  it.each(['fetched', 'blocked', null] as const)('should hide retry for status %s', (metadataStatus) => {
    expect(createWrapper(null, { metadataStatus }).find('[data-testid=nft-retry-metadata]').exists()).toBe(false);
  });

  it('should show failed attempts inline and allow another retry', async () => {
    const wrapper = createWrapper(null, { metadataStatus: 'failed' });
    const button = wrapper.get('[data-testid=nft-retry-metadata]');
    runTask.mockResolvedValueOnce(ok('missing')).mockResolvedValueOnce(err(TaskFailed({ message: 'NFT is no longer held' })));
    await button.trigger('click');
    await flushPromises();
    expect(wrapper.get('[role=alert]').text()).toBe('nft_gallery.metadata_unavailable');
    await button.trigger('click');
    await flushPromises();
    expect(wrapper.get('[role=alert]').text()).toBe('NFT is no longer held');
    expect(wrapper.emitted('metadata-updated')).toBeUndefined();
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

  it('should say where a price that the user did not set comes from', () => {
    expect(createWrapper().text()).not.toContain('nft_balance_table.price_source');
    expect(createWrapper(null, { priceSource: 'floor' }).text()).toContain('nft_balance_table.price_source.floor');
    expect(createWrapper(null, { priceSource: 'opensea' }).text()).toContain('nft_balance_table.price_source.opensea');
  });

  it('should leave the whitelist alone when the question is cancelled', async () => {
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=nft-allow-domain]').trigger('click');
    await wrapper.find('[data-testid=inline-confirm-cancel]').trigger('click');

    expect(write).not.toHaveBeenCalled();
    expect(wrapper.find('[data-testid=inline-confirm]').exists()).toBe(false);
  });

  it('should keep the unlock button out of the link to the NFT', () => {
    const wrapper = createWrapper('cdn.example.com', { externalLink: 'https://example.com/punk' });

    expect(wrapper.find('[data-testid=nft-external-link]').exists()).toBe(true);
    expect(wrapper.find('[data-testid=nft-allow-domain]').exists()).toBe(true);
    expect(wrapper.find('a [data-testid=nft-allow-domain]').exists()).toBe(false);
  });

  it('should show how many an ERC1155 token the account holds', () => {
    const wrapper = createWrapper(null, { amount: bigNumberify(12), value: bigNumberify(18000) });

    expect(wrapper.find('[data-testid=nft-amount]').text()).toBe('nft_gallery.amount_badge::12');
    expect(wrapper.text()).toContain('nft_gallery.each');
  });

  it('should hide and scramble the amount in privacy mode', () => {
    set(shouldShowAmount, false);
    const wrapper = createWrapper(null, { amount: bigNumberify(37), value: bigNumberify(370) });
    const badge = wrapper.find('[data-testid=nft-amount]');

    expect(badge.classes()).toContain('blur');
    expect(badge.text()).toBe('nft_gallery.amount_badge::74');
    expect(badge.attributes('aria-label')).toBe('nft_gallery.amount::74');
  });

  it('should scramble the amount when the data is scrambled', () => {
    set(scrambleData, true);
    const wrapper = createWrapper(null, { amount: bigNumberify(37), value: bigNumberify(370) });
    const badge = wrapper.find('[data-testid=nft-amount]');

    expect(badge.classes()).not.toContain('blur');
    expect(badge.text()).toBe('nft_gallery.amount_badge::74');
  });

  it('should not badge a single NFT', () => {
    const wrapper = createWrapper();

    expect(wrapper.find('[data-testid=nft-amount]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain('nft_gallery.each');
  });

  it('should say there is no price instead of showing a zero', () => {
    const wrapper = createWrapper(null, { price: bigNumberify(0), priceInAsset: bigNumberify(0), value: bigNumberify(0) });

    expect(wrapper.find('[data-testid=nft-no-price]').exists()).toBe(true);
  });

  it('should show a blocked image apart from a missing one', () => {
    expect(createWrapper().find('[data-testid=nft-media-blocked]').exists()).toBe(true);
  });

  it('should name the collection unless an open collection already does', async () => {
    const wrapper = createWrapper();
    expect(wrapper.find('[data-testid=nft-card-collection]').exists()).toBe(true);

    await wrapper.setProps({ hideCollection: true });

    expect(wrapper.find('[data-testid=nft-card-collection]').exists()).toBe(false);
  });
});
