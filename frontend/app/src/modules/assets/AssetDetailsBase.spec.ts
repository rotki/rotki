import type { StubInstance } from '@test/utils/component-vm';
import type { NftAsset } from '@/modules/assets/nfts';
import type { AssetActions, AssetDisplay, AssetResolution } from '@/modules/assets/types';
import { createCustomPinia } from '@test/utils/create-pinia';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, nextTick, ref } from 'vue';
import AssetDetailsBase from '@/modules/assets/AssetDetailsBase.vue';

type AnyPropsWrapper = VueWrapper<StubInstance>;

const { navigateToDetails, setConfirm } = vi.hoisted(() => ({
  navigateToDetails: vi.fn<() => Promise<void>>(),
  setConfirm: vi.fn<(value: boolean) => void>(),
}));

vi.mock('@/modules/assets/use-asset-page-navigation', () => ({
  useAssetPageNavigation: (): { navigateToDetails: () => Promise<void> } => ({ navigateToDetails }),
}));

const ASSET: NftAsset = {
  identifier: 'eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F',
  isCustomAsset: false,
  name: 'Dai Stablecoin',
  symbol: 'DAI',
};

const AppImage = {
  name: 'AppImage',
  props: ['src', 'size', 'fit'],
  template: '<img data-testid="app-image" :src="src" />',
};

/** Declares `changeable`, which the real AssetIcon does not, so the regression test below can see it. */
const AssetIcon = {
  name: 'AssetIcon',
  props: ['identifier', 'size', 'showChain', 'forceChain', 'resolutionOptions', 'optimizeForVirtualScroll', 'changeable'],
  template: '<div data-testid="asset-icon" />',
};

const AssetDetailsMenuContent = {
  name: 'AssetDetailsMenuContent',
  props: ['asset', 'iconOnly', 'hideActions', 'isCollectionParent'],
  template: '<div data-testid="menu-content" />',
  methods: { setConfirm },
};

/** Pass-through stand-in for the real menu, which needs a popper. */
const RuiMenu = {
  name: 'RuiMenu',
  props: { modelValue: Boolean, lazy: Boolean },
  template: '<div data-testid="rui-menu"><slot name="activator" :attrs="{}" /><slot /></div>',
};

describe('assetDetailsBase', () => {
  interface Props {
    asset?: NftAsset;
    display?: AssetDisplay;
    actions?: AssetActions;
    resolution?: AssetResolution;
  }

  function createWrapper(props: Props = {}): VueWrapper {
    return mount(AssetDetailsBase, {
      global: {
        plugins: [createCustomPinia()],
        stubs: { AppImage, AssetDetailsMenuContent, AssetIcon, RuiMenu },
      },
      props: { asset: ASSET, ...props },
    });
  }

  function icon(wrapper: VueWrapper): AnyPropsWrapper {
    return wrapper.findComponent<StubInstance>({ name: 'AssetIcon' });
  }

  function listItem(wrapper: VueWrapper): AnyPropsWrapper {
    return wrapper.findComponent<StubInstance>({ name: 'ListItem' });
  }

  function menuContent(wrapper: VueWrapper): AnyPropsWrapper {
    return wrapper.findComponent<StubInstance>({ name: 'AssetDetailsMenuContent' });
  }

  function appImage(wrapper: VueWrapper): AnyPropsWrapper {
    return wrapper.findComponent<StubInstance>({ name: 'AppImage' });
  }

  beforeEach(() => {
    setActivePinia(createCustomPinia());
  });

  describe('display defaults', () => {
    it('should fall back to the default size when no display bag is given', () => {
      expect(icon(createWrapper()).props('size')).toBe('30px');
    });

    it('should use the size from the display bag', () => {
      expect(icon(createWrapper({ display: { size: '48px' } })).props('size')).toBe('48px');
    });

    it('should keep the default size when the display bag holds an explicit undefined, which a spread would take as the value', () => {
      expect(icon(createWrapper({ display: { size: undefined } })).props('size')).toBe('30px');
    });

    it('should draw a roomy list item by default', () => {
      expect(listItem(createWrapper()).props('size')).toBe('md');
    });

    it('should draw a compact list item when dense', () => {
      expect(listItem(createWrapper({ display: { dense: true } })).props('size')).toBe('sm');
    });

    it('should forward optimizeForVirtualScroll to the icon', () => {
      expect(icon(createWrapper({ display: { optimizeForVirtualScroll: true } })).props('optimizeForVirtualScroll')).toBe(true);
    });
  });

  describe('resolution defaults', () => {
    it('should associate the asset by default', () => {
      expect(icon(createWrapper()).props('resolutionOptions')).toStrictEqual({ associate: true });
    });

    it('should not associate the asset when the resolution bag says so', () => {
      expect(icon(createWrapper({ resolution: { enableAssociation: false } })).props('resolutionOptions')).toStrictEqual({ associate: false });
    });

    it('should not pass changeable to the icon, neither as a prop nor as a stray attribute', () => {
      const wrapper = createWrapper();

      expect(icon(wrapper).props('changeable')).toBeUndefined();
      expect(wrapper.find('[data-testid="asset-icon"]').attributes('changeable')).toBeUndefined();
    });

    it('should show the chain by default', () => {
      expect(icon(createWrapper()).props('showChain')).toBe(true);
    });

    it('should hide the chain for a collection parent, which stands for several chains', () => {
      expect(icon(createWrapper({ resolution: { isCollectionParent: true } })).props('showChain')).toBe(false);
    });

    it('should forward forceChain to the icon', () => {
      expect(icon(createWrapper({ resolution: { forceChain: 'optimism' } })).props('forceChain')).toBe('optimism');
    });

    it('should tell the menu content whether this is a collection parent', () => {
      const wrapper = createWrapper({ resolution: { isCollectionParent: true } });

      expect(menuContent(wrapper).props('isCollectionParent')).toBe(true);
    });
  });

  describe('actions', () => {
    it('should leave setting the menu up to its first use', () => {
      expect(createWrapper().findComponent({ name: 'RuiMenu' }).props('lazy')).toBe(true);
    });

    it('should close the menu on a second click of its button', async () => {
      const wrapper = createWrapper();
      const button = (): ReturnType<VueWrapper['find']> => wrapper.find('button[aria-label="common.actions.more"]');

      await button().trigger('click');
      expect(wrapper.findComponent({ name: 'RuiMenu' }).props('modelValue')).toBe(true);

      await button().trigger('click');
      expect(wrapper.findComponent({ name: 'RuiMenu' }).props('modelValue')).toBe(false);
    });

    it('should drop a pending delete confirmation when the menu closes', async () => {
      const wrapper = createWrapper();
      const button = (): ReturnType<VueWrapper['find']> => wrapper.find('button[aria-label="common.actions.more"]');

      await button().trigger('click');
      expect(setConfirm).not.toHaveBeenCalled();

      await button().trigger('click');
      expect(setConfirm).toHaveBeenCalledWith(false);
    });

    it('should open the asset page from a click on the row', async () => {
      navigateToDetails.mockResolvedValue(undefined);
      const wrapper = createWrapper();

      await listItem(wrapper).trigger('click');

      expect(navigateToDetails).toHaveBeenCalledOnce();
    });

    it('should not open the asset page from the row when the menu is hidden', async () => {
      const wrapper = createWrapper({ actions: { hideMenu: true } });

      await listItem(wrapper).trigger('click');

      expect(navigateToDetails).not.toHaveBeenCalled();
    });

    it('should open the menu from the first click of its button', async () => {
      const wrapper = createWrapper();

      await wrapper.find('button[aria-label="common.actions.more"]').trigger('click');

      expect(wrapper.findComponent({ name: 'RuiMenu' }).props('modelValue')).toBe(true);
    });

    it('should skip the menu entirely when hideMenu is set', () => {
      const wrapper = createWrapper({ actions: { hideMenu: true } });

      expect(wrapper.find('[data-testid="rui-menu"]').exists()).toBe(false);
      expect(listItem(wrapper).exists()).toBe(true);
    });

    it('should render the bare image when hideMenu and iconOnly are both set', () => {
      const wrapper = createWrapper({ actions: { hideMenu: true }, display: { iconOnly: true } });

      expect(wrapper.find('[data-testid="rui-menu"]').exists()).toBe(false);
      expect(listItem(wrapper).exists()).toBe(false);
      expect(icon(wrapper).exists()).toBe(true);
    });

    it('should forward hideActions to the menu content', () => {
      const wrapper = createWrapper({ actions: { hideActions: true } });

      expect(menuContent(wrapper).props('hideActions')).toBe(true);
    });

    it('should not hide the menu actions by default', () => {
      expect(menuContent(createWrapper()).props('hideActions')).toBe(false);
    });
  });

  describe('with the real menu', () => {
    function createRealMenuWrapper(): VueWrapper {
      return mount(AssetDetailsBase, {
        attachTo: document.body,
        global: {
          plugins: [createCustomPinia()],
          stubs: { AppImage, AssetDetailsMenuContent, AssetIcon },
        },
        props: { asset: ASSET },
      });
    }

    it('should open the menu from a right click on the row', async () => {
      const wrapper = createRealMenuWrapper();

      await listItem(wrapper).trigger('contextmenu');
      await flushPromises();

      await vi.waitFor(() => expect(document.body.querySelector('[data-testid="menu-content"]')).not.toBeNull());
    });
  });

  describe('image source', () => {
    it('should draw the asset icon when the asset has no image url', () => {
      const wrapper = createWrapper();

      expect(icon(wrapper).exists()).toBe(true);
      expect(wrapper.find('[data-testid="app-image"]').exists()).toBe(false);
    });

    it('should draw the image url when the asset has one', () => {
      const wrapper = createWrapper({ asset: { ...ASSET, imageUrl: 'data:image/png;base64,AAAA' } });

      expect(wrapper.find('[data-testid="app-image"]').attributes('src')).toBe('data:image/png;base64,AAAA');
      expect(icon(wrapper).exists()).toBe(false);
    });

    it('should draw the icon while the server of the image is not allowed', () => {
      const wrapper = createWrapper({ asset: { ...ASSET, imageUrl: 'https://example.com/nft.png' } });

      expect(wrapper.find('[data-testid="app-image"]').exists()).toBe(false);
      expect(icon(wrapper).exists()).toBe(true);
    });

    it('should size the image url with the same display size', () => {
      const wrapper = createWrapper({ asset: { ...ASSET, imageUrl: 'data:image/png;base64,AAAA' }, display: { size: '48px' } });

      expect(appImage(wrapper).props('size')).toBe('48px');
    });
  });

  describe('subtitle', () => {
    it('should show the name under the symbol', () => {
      expect(listItem(createWrapper()).props('subtitle')).toBe('Dai Stablecoin');
    });

    it('should leave the name out when it only repeats the symbol', () => {
      const wrapper = createWrapper({ asset: { ...ASSET, name: 'eth', symbol: 'ETH' } });

      expect(listItem(wrapper).props('title')).toBe('ETH');
      expect(listItem(wrapper).props('subtitle')).toBe('');
    });
  });

  describe('title suffix', () => {
    const show = ref<boolean>(false);
    const ring = ref<'warning' | undefined>();
    let mounts = 0;
    const Suffix = defineComponent({
      mounted: () => {
        mounts += 1;
      },
      template: '<span data-testid="suffix">{{ $props.text }}</span>',
      props: ['text'],
    });
    const Host = defineComponent({
      components: { AssetDetailsBase, Suffix },
      setup: () => ({ asset: ASSET, ring, show }),
      template: `<AssetDetailsBase :asset="asset" :display="{ ring }">
        <template v-if="show" #title-suffix><Suffix text="spam" /></template>
      </AssetDetailsBase>`,
    });

    function mountHost(): VueWrapper {
      return mount(Host, {
        global: {
          plugins: [createCustomPinia()],
          stubs: { AppImage, AssetDetailsMenuContent, AssetIcon, RuiMenu },
        },
      });
    }

    beforeEach(() => {
      show.value = false;
      ring.value = undefined;
      mounts = 0;
    });

    it('should put a late subtitle on the second line, in place of the asset name', async () => {
      const SubtitleHost = defineComponent({
        components: { AssetDetailsBase, Suffix },
        setup: () => ({ asset: ASSET, show }),
        template: `<AssetDetailsBase :asset="asset">
          <template v-if="show" #subtitle><Suffix text="spam" /></template>
        </AssetDetailsBase>`,
      });
      const wrapper = mount(SubtitleHost, {
        global: {
          plugins: [createCustomPinia()],
          stubs: { AppImage, AssetDetailsMenuContent, AssetIcon, RuiMenu },
        },
      });
      expect(wrapper.find('[data-testid=suffix]').exists()).toBe(false);

      show.value = true;
      await nextTick();
      await nextTick();

      expect(wrapper.get('[data-testid=list-subtitle]').text()).toBe('spam');
    });

    it('should show a suffix that arrives after the first render, as a late spam estimate does', async () => {
      const wrapper = mountHost();
      expect(wrapper.find('[data-testid=suffix]').exists()).toBe(false);

      show.value = true;
      await nextTick();
      await nextTick();

      expect(wrapper.get('[data-testid=list-title] [data-testid=suffix]').text()).toBe('spam');
    });

    it('should keep the suffix mounted when the parent re-renders, so an open popover stays open', async () => {
      show.value = true;
      mountHost();
      await nextTick();

      ring.value = 'warning';
      await nextTick();
      ring.value = undefined;
      await nextTick();

      expect(mounts).toBe(1);
    });
  });
});
