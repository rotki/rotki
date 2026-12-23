import type { GalleryNft, NftCollectionHolding } from '@/modules/assets/nfts';
import { bigNumberify } from '@rotki/common';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import NftGallery from '@/modules/balances/nft/NftGallery.vue';

const { data, openCollection } = await vi.hoisted(async () => {
  const { ref, shallowRef } = await import('vue');
  return {
    data: {
      collections: shallowRef<NftCollectionHolding[]>([]),
      nfts: shallowRef<GalleryNft[]>([]),
    },
    openCollection: ref<string | undefined>(undefined),
  };
});

vi.mock('@/modules/balances/nft/use-nft-gallery-data', async () => {
  const { computed, ref } = await import('vue');
  return {
    useNftGalleryData: (): object => ({
      collections: data.collections,
      error: ref<string>(''),
      fetchNfts: vi.fn(async () => {}),
      loading: ref<boolean>(false),
      nfts: computed<GalleryNft[]>(() => data.nfts.value),
      perAccount: computed(() => ({ '0x1': data.nfts.value })),
    }),
  };
});

vi.mock('@/modules/balances/nft/use-nft-open-collection', () => ({
  useNftOpenCollection: (): object => ({
    close: vi.fn(async () => {
      openCollection.value = undefined;
      return Promise.resolve();
    }),
    open: vi.fn(async (address: string) => {
      openCollection.value = address;
      return Promise.resolve();
    }),
    openCollection,
  }),
}));

const APES = '0x00000000000000000000000000000000000000a1';
const PUNKS = '0x00000000000000000000000000000000000000b2';

function nft(contract: string, id: number, value: number): GalleryNft {
  return {
    address: '0x1',
    amount: bigNumberify(1),
    backgroundColor: null,
    blockedDomain: null,
    collection: { address: contract, name: contract === APES ? 'Apes' : 'Punks' },
    externalLink: undefined,
    imageUrl: null,
    isFloorPrice: false,
    name: `#${id}`,
    permalink: null,
    price: bigNumberify(value),
    priceAsset: 'ETH',
    priceInAsset: bigNumberify(1),
    tokenIdentifier: `_nft_${contract}_${id}`,
    value: bigNumberify(value),
  };
}

function holding(address: string, nfts: number, shown: number, value: number): NftCollectionHolding {
  return { address, name: address === APES ? 'Apes' : 'Punks', nfts, owner: '0x1', shown, value: bigNumberify(value) };
}

/** Without premium the backend sends the 2 most valuable NFTs, and counts the 12 others in the holdings. */
function freePlan(): void {
  set(data.nfts, [nft(PUNKS, 1, 500), nft(APES, 1, 50)]);
  set(data.collections, [holding(APES, 13, 1, 170), holding(PUNKS, 1, 1, 500)]);
}

function premiumPlan(): void {
  set(data.nfts, [nft(PUNKS, 1, 500), ...Array.from({ length: 13 }, (_, index) => nft(APES, index + 1, index === 0 ? 50 : 10))]);
  set(data.collections, [holding(APES, 13, 13, 170), holding(PUNKS, 1, 1, 500)]);
}

function createWrapper(attachTo?: HTMLElement): VueWrapper {
  return mount(NftGallery, {
    attachTo,
    global: {
      stubs: {
        HashLink: true,
        FiatDisplay: { props: ['value'], template: '<span class="fiat">{{ value.toFixed() }}</span>' },
        NftGalleryActions: true,
        NftGalleryFilters: { template: '<div><slot /></div>' },
        NftGalleryItem: { props: ['item'], template: '<div data-testid="nft-card">{{ item.name }}</div>' },
        NftLockedTile: { props: ['count', 'value'], template: '<div data-testid="nft-locked-tile">{{ count }} {{ value.toFixed() }}</div>' },
        NftMedia: true,
        PlanLimitMessage: { props: ['limit', 'total'], template: '<div data-testid="nft-gallery-plan-limit">{{ limit }}/{{ total }}</div>' },
        RuiTablePagination: true,
        TablePageLayout: { template: '<div><slot name="title" /><slot /></div>' },
      },
    },
  });
}

async function showAllNfts(wrapper: VueWrapper): Promise<void> {
  const button = wrapper.find('[data-testid=nft-gallery-view]').findAll('button').find(item => item.text() === 'nft_gallery.view.nfts');
  await button?.trigger('click');
  await nextTick();
}

describe('modules/balances/nft/NftGallery', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    set(openCollection, undefined);
  });

  describe('without premium', () => {
    beforeEach(() => {
      freePlan();
    });

    it('should total all the NFTs that are held, also the ones past the limit', () => {
      const wrapper = createWrapper();

      const summary = wrapper.find('[data-testid=nft-gallery-summary]');
      expect(summary.find('.fiat').text()).toBe('670');
      expect(summary.find('[data-testid=nft-gallery-plan-limit]').text()).toBe('2/14');
    });

    it('should list the collections by value and tell which are shown in part', () => {
      const wrapper = createWrapper();

      const tiles = wrapper.findAll('[data-testid=nft-collection-tile]');
      expect(tiles.map(tile => tile.find('.fiat').text())).toEqual(['500', '170']);
      expect(tiles[0].find('[data-testid=nft-collection-partial]').exists()).toBe(false);
      expect(tiles[1].find('[data-testid=nft-collection-partial]').text()).toContain('nft_gallery.collection.shown');
    });

    it('should end the list of all NFTs with a tile for the hidden ones and their value', async () => {
      const wrapper = createWrapper();
      await showAllNfts(wrapper);

      expect(wrapper.findAll('[data-testid=nft-card]').map(card => card.text())).toEqual(['#1', '#1']);
      expect(wrapper.find('[data-testid=nft-locked-tile]').text()).toBe('12 120');
    });

    it('should end an open collection with a tile for its hidden NFTs', async () => {
      const wrapper = createWrapper();
      await wrapper.findAll('[data-testid=nft-collection-tile]')[1].trigger('click');
      await nextTick();

      expect(wrapper.find('[data-testid=nft-collection-header]').text()).toContain('Apes');
      expect(wrapper.findAll('[data-testid=nft-card]')).toHaveLength(1);
      expect(wrapper.find('[data-testid=nft-locked-tile]').text()).toBe('12 120');
    });

    it('should not add a locked tile to a collection that is shown in full', async () => {
      const wrapper = createWrapper();
      await wrapper.findAll('[data-testid=nft-collection-tile]')[0].trigger('click');
      await nextTick();

      expect(wrapper.find('[data-testid=nft-locked-tile]').exists()).toBe(false);
    });
  });

  describe('with premium', () => {
    beforeEach(() => {
      premiumPlan();
    });

    it('should total the NFTs without a plan limit message', () => {
      const wrapper = createWrapper();

      const summary = wrapper.find('[data-testid=nft-gallery-summary]');
      expect(summary.find('.fiat').text()).toBe('670');
      expect(summary.find('[data-testid=nft-gallery-plan-limit]').exists()).toBe(false);
      expect(wrapper.find('[data-testid=nft-collection-partial]').exists()).toBe(false);
    });

    it('should list every NFT without a locked tile', async () => {
      const wrapper = createWrapper();
      await showAllNfts(wrapper);

      expect(wrapper.find('[data-testid=nft-locked-tile]').exists()).toBe(false);
    });

    it('should open a collection with all its NFTs, the most valuable first', async () => {
      const wrapper = createWrapper();
      await wrapper.findAll('[data-testid=nft-collection-tile]')[1].trigger('click');
      await nextTick();

      const cards = wrapper.findAll('[data-testid=nft-card]');
      expect(cards[0].text()).toBe('#1');
      expect(wrapper.find('[data-testid=nft-locked-tile]').exists()).toBe(false);
    });
  });

  it('should label the pager with NFTs instead of rows', async () => {
    freePlan();
    const wrapper = createWrapper();
    await showAllNfts(wrapper);

    expect(wrapper.find('rui-table-pagination-stub').attributes('perpagelabel')).toBe('nft_gallery.per_page');
  });

  it('should list every NFT when the route names a collection the accounts do not hold', async () => {
    freePlan();
    set(openCollection, '0x00000000000000000000000000000000000000c3');
    const wrapper = createWrapper();
    await showAllNfts(wrapper);

    expect(wrapper.find('[data-testid=nft-collection-header]').exists()).toBe(false);
    expect(wrapper.findAll('[data-testid=nft-card]').map(card => card.text())).toEqual(['#1', '#1']);
  });

  it('should go back to the collections from an open one', async () => {
    freePlan();
    const wrapper = createWrapper();
    await wrapper.findAll('[data-testid=nft-collection-tile]')[1].trigger('click');
    await nextTick();

    await wrapper.find('[data-testid=nft-collection-back]').trigger('click');
    await nextTick();

    expect(wrapper.find('[data-testid=nft-collection-header]').exists()).toBe(false);
    expect(wrapper.findAll('[data-testid=nft-collection-tile]')).toHaveLength(2);
  });

  it('should focus the collection name on open and its tile again on the way back', async () => {
    freePlan();
    const attached = createWrapper(document.body);
    await attached.findAll('[data-testid=nft-collection-tile]')[1].trigger('click');
    await flushPromises();

    expect(document.activeElement?.textContent?.trim()).toBe('Apes');
    expect(document.activeElement?.tagName).toBe('H2');

    await attached.find('[data-testid=nft-collection-back]').trigger('click');
    await flushPromises();

    expect(document.activeElement?.getAttribute('data-collection')).toBe(APES);
    attached.unmount();
  });

  it('should leave focus alone when a link opens a collection', async () => {
    freePlan();
    set(openCollection, APES);
    const attached = createWrapper(document.body);
    await flushPromises();

    expect(document.activeElement).toBe(document.body);
    attached.unmount();
  });
});
