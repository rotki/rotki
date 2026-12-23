import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import { defineComponent } from 'vue';
import NftPriceSourceLabel from '@/modules/balances/nft/NftPriceSourceLabel.vue';
import NonFungibleBalances from '@/modules/balances/non-fungible/components/NonFungibleBalances.vue';

const { rows } = vi.hoisted(() => ({
  rows: [
    { id: '_nft_0x1_1', priceSource: 'floor', manuallyInput: false, price: '5', priceAsset: 'ETH', priceInAsset: '1' },
    { id: '_nft_0x1_2', priceSource: null, manuallyInput: false, price: '10', priceAsset: 'ETH', priceInAsset: '2' },
  ],
}));

vi.mock('@/modules/assets/use-assets-store', async () => {
  const { computed } = await import('vue');
  return { useAssetsStore: (): Record<string, unknown> => ({ useIsAssetIgnored: () => computed(() => false) }) };
});

vi.mock('@/modules/balances/non-fungible/use-nft-data', async () => {
  const { ref } = await import('vue');
  return {
    useNftData: (): Record<string, unknown> => ({
      cols: ref([]),
      currencySymbol: ref('USD'),
      data: ref(rows),
      dataLoading: ref(false),
      error: ref(),
      fetchData: vi.fn(async () => {}),
      modelIgnoredAssetsHandling: ref('exclude'),
      pagination: ref({ limit: 10, page: 1, total: 2 }),
      refreshNonFungibleBalances: vi.fn(async () => {}),
      sectionLoading: ref(false),
      sort: ref([]),
      totalValue: ref(),
    }),
  };
});

vi.mock('@/modules/balances/non-fungible/use-nft-price-management', async () => {
  const { ref } = await import('vue');
  return {
    useNftPriceManagement: (): Record<string, unknown> => ({
      customPrice: ref(),
      deleteConfirm: vi.fn(),
      deletePrice: vi.fn(),
      hasCustomPrice: vi.fn(() => false),
      modelOpenPriceDialog: ref(false),
      setPriceForm: vi.fn(),
    }),
  };
});

vi.mock('@/modules/balances/non-fungible/use-nft-asset-ignoring', async () => {
  const { ref } = await import('vue');
  return {
    useNftAssetIgnoring: (): Record<string, unknown> => ({
      massIgnore: vi.fn(),
      modelSelected: ref([]),
      toggleIgnoreAsset: vi.fn(),
    }),
  };
});

/** Renders only the price cell of each row, which is where the floor price label goes. */
const TableStub = defineComponent({
  props: ['rows'],
  template: `<div>
    <div v-for="row in rows" :key="row.id" :data-row="row.id">
      <slot name="item.price" :row="row" />
    </div>
  </div>`,
});

function createWrapper(): VueWrapper<InstanceType<typeof NonFungibleBalances>> {
  return mount(NonFungibleBalances, {
    global: {
      stubs: {
        FiatDisplay: true,
        LatestPriceFormDialog: true,
        NftPriceSourceLabel: true,
        NonFungibleBalancesActions: true,
        RuiDataTable: TableStub,
        TablePageLayout: { template: '<div><slot /></div>' },
      },
    },
  });
}

describe('modules/balances/non-fungible/components/NonFungibleBalances', () => {
  it('should label the collection floor and leave prices without a source unlabeled', async () => {
    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.find('[data-row="_nft_0x1_1"]').getComponent(NftPriceSourceLabel).props('source')).toBe('floor');
    expect(wrapper.find('[data-row="_nft_0x1_2"]').findComponent(NftPriceSourceLabel).exists()).toBe(false);
  });
});
