import { type AssetBalanceWithPrice, bigNumberify, Zero } from '@rotki/common';
import { type DOMWrapper, mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, type Pinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { type Component, computed, type ComputedRef, defineComponent, h, nextTick, ref, type VNode } from 'vue';
import { useBalancePricesStore } from '@/modules/balances/use-balance-prices-store';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import DashboardAssetTable from '@/modules/dashboard/DashboardAssetTable.vue';
import { DashboardTableType } from '@/modules/settings/types/frontend-settings';

const pendingAssets = ref<Set<string>>(new Set());
const tracksNothing = ref<boolean>(false);

vi.mock('@/modules/accounts/use-tracked-accounts-row', () => ({
  useTrackedAccountsRow: (): object => ({
    raised: computed(() => get(tracksNothing)),
  }),
}));

vi.mock('@/modules/assets/prices/use-price-utils', async () => {
  const { computed: createComputed } = await import('vue');
  const { One } = await import('@rotki/common');
  return {
    usePriceUtils: vi.fn(() => ({
      getAssetPrice: (): typeof One => One,
      getAssetPriceOracle: (): string => '',
      getExchangeRate: (): typeof One => One,
      hasCachedPrice: (): boolean => true,
      isManualAssetPrice: (): boolean => false,
      isPricePending: (asset: string): boolean => get(pendingAssets).has(asset),
      useAssetPrice: (): ComputedRef<typeof One> => createComputed(() => One),
      useAssetPriceOracle: (): ComputedRef<string> => createComputed(() => ''),
      useExchangeRate: (): ComputedRef<typeof One> => createComputed(() => One),
      useIsManualAssetPrice: (): ComputedRef<boolean> => createComputed(() => false),
    })),
  };
});

/** Renders only the slots under test, so the assertions do not depend on RuiDataTable internals. */
const RuiDataTableStub = defineComponent({
  props: {
    empty: { default: undefined, type: Object },
    hidePagination: { default: false, type: Boolean },
    pagination: { default: undefined, type: Object },
    rows: { default: () => [], type: Array },
  },
  setup(props, { slots }): () => VNode {
    return () => h('div', { 'data-page': props.pagination?.page, 'data-pager': props.hidePagination ? 'hidden' : 'shown' }, [
      ...props.rows.map(row => h('div', slots['item.value']?.({ row }))),
      ...props.rows.map(row => h('div', { 'data-slot': 'price' }, slots['item.price']?.({ row }))),
      h('div', slots['body.append']?.({})),
      ...(props.rows.length === 0 ? [h('div', { 'data-testid': 'empty' }, props.empty?.description)] : []),
    ]);
  },
});

function valueStub(testId: string): Component {
  return defineComponent({
    props: {
      asset: { default: '', type: String },
      loading: { default: false, type: Boolean },
      value: { default: undefined, type: Object },
    },
    setup(props): () => VNode {
      return () => h('span', {
        'data-asset': props.asset,
        'data-loading': props.loading ? 'true' : 'false',
        'data-testid': testId,
        'data-value': props.value?.toFixed(),
      });
    },
  });
}

function createBalance(asset: string, overrides: Partial<AssetBalanceWithPrice> = {}): AssetBalanceWithPrice {
  return {
    amount: bigNumberify(3),
    asset,
    price: bigNumberify(2),
    value: bigNumberify(6),
    ...overrides,
  };
}

function createBalances(count: number): AssetBalanceWithPrice[] {
  return Array.from({ length: count }, (_, index) => createBalance(`A${index}`));
}

describe('dashboardAssetTable', () => {
  let wrapper: VueWrapper<InstanceType<typeof DashboardAssetTable>>;
  let pinia: Pinia;

  function createWrapper(
    balances: AssetBalanceWithPrice[],
    tableType: DashboardTableType = DashboardTableType.ASSETS,
  ): VueWrapper<InstanceType<typeof DashboardAssetTable>> {
    return mount(DashboardAssetTable, {
      global: {
        plugins: [pinia],
        stubs: {
          AssetValueDisplay: valueStub('row-value'),
          DashboardExpandableTable: { props: ['count'], template: '<div :data-count="count"><slot name="details" /><slot /></div>' },
          FiatDisplay: valueStub('total-value'),
          RowAppend: { template: '<div><slot /></div>' },
          RuiDataTable: RuiDataTableStub,
          RuiTextField: {
            emits: ['update:modelValue'],
            props: { modelValue: { default: '', type: String } },
            template: '<input data-testid="search" :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
          },
          VisibleColumnsSelector: true,
        },
      },
      props: {
        balances,
        tableType,
        title: 'Assets',
      },
    });
  }

  const rowValues = (): Record<string, string> => Object.fromEntries(
    wrapper.findAll('[data-testid=row-value]').map(el => [el.attributes('data-asset') ?? '', el.attributes('data-loading') ?? '']),
  );
  /** The total's FiatDisplay, not the per-row price cells, which share the stub. */
  const totals = (): DOMWrapper<Element>[] => wrapper.findAll('[data-testid=total-value]')
    .filter(el => !el.element.closest('[data-slot=price]'));
  const totalValues = (): string[] => totals().map(el => el.attributes('data-loading') ?? '');

  beforeEach(() => {
    pinia = createPinia();
    setActivePinia(pinia);
    set(pendingAssets, new Set());
    set(tracksNothing, false);
    // past the login load, so rows follow the live order unless a test holds them
    useBalanceRefreshState().settleFirstLoad();
  });

  afterEach(() => {
    wrapper?.unmount();
  });

  it('should distinguish an unknown count from a loaded empty table', async () => {
    wrapper = createWrapper([]);
    await wrapper.setProps({ loading: true });
    expect(wrapper.find('[data-count]').exists()).toBe(false);
    await wrapper.setProps({ balances: createBalances(2) });
    expect(wrapper.get('[data-count]').attributes('data-count')).toBe('2');
    await wrapper.setProps({ balances: [], loading: false });
    expect(wrapper.get('[data-count]').attributes('data-count')).toBe('0');
  });

  describe('the empty assets table', () => {
    it('should stay neutral when nothing is tracked, since the card above already shows the tracked accounts row', () => {
      set(tracksNothing, true);
      wrapper = createWrapper([]);

      expect(wrapper.find('[data-testid=empty]').text()).toBe('data_table.no_data');
    });

    it('should say balances are on their way once something is tracked', () => {
      wrapper = createWrapper([]);

      expect(wrapper.find('[data-testid=empty]').text()).toBe('dashboard_asset_table.no_assets');
    });

    it('should keep the other dashboard tables neutral, since they say nothing about tracking', () => {
      wrapper = createWrapper([], DashboardTableType.LIABILITIES);

      expect(wrapper.find('[data-testid=empty]').text()).toBe('data_table.no_data');
    });
  });

  it('should name the unknown price marker and let the keyboard reach it', () => {
    useBalancePricesStore().prices = {
      ETH: { isManualPrice: false, oracle: 'blockchain', priceMissing: true, value: Zero },
    };
    wrapper = createWrapper([createBalance('ETH'), createBalance('DAI')]);

    const markers = wrapper.findAll('[data-testid=dashboard-asset-price-unknown]');
    expect(markers).toHaveLength(1);
    expect(markers[0].attributes('tabindex')).toBe('0');
    expect(markers[0].attributes('role')).toBe('img');
    expect(markers[0].attributes('aria-label')).toBe('dashboard_asset_table.price_unknown');
  });

  it('should show the value once every price is known', () => {
    wrapper = createWrapper([createBalance('ETH'), createBalance('DAI')]);

    expect(rowValues()).toEqual({ DAI: 'false', ETH: 'false' });
    expect(totalValues().every(loading => loading === 'false')).toBe(true);
  });

  it('should load the value of a row whose price has not arrived', () => {
    set(pendingAssets, new Set(['ETH']));
    wrapper = createWrapper([
      createBalance('ETH', { price: bigNumberify(-1), value: Zero }),
      createBalance('DAI'),
    ]);

    expect(rowValues()).toEqual({ DAI: 'false', ETH: 'true' });
  });

  it('should load a group whose member is unpriced, even when the group itself is priced', () => {
    set(pendingAssets, new Set(['USDC_BASE']));
    wrapper = createWrapper([
      createBalance('USDC', { breakdown: [createBalance('USDC'), createBalance('USDC_BASE')] }),
    ]);

    expect(rowValues()).toEqual({ USDC: 'true' });
  });

  it('should load the total while any row is unpriced', () => {
    set(pendingAssets, new Set(['ETH']));
    wrapper = createWrapper([createBalance('ETH'), createBalance('DAI')]);

    expect(totalValues()).toContain('true');
  });

  it('should leave the total row out when the single row is its own total', () => {
    wrapper = createWrapper([createBalance('ETH')]);

    expect(totalValues()).toHaveLength(0);
  });

  it('should offer search only once there are more rows than fit in view', () => {
    wrapper = createWrapper(createBalances(10));
    expect(wrapper.find('[data-testid=search]').exists()).toBe(false);

    wrapper.unmount();
    wrapper = createWrapper(createBalances(11));
    expect(wrapper.find('[data-testid=search]').exists()).toBe(true);
  });

  it('should hide the pager while every rows-per-page option fits all rows, and show it once one does not', () => {
    wrapper = createWrapper(createBalances(10));
    expect(wrapper.get('[data-pager]').attributes('data-pager')).toBe('hidden');

    wrapper.unmount();
    wrapper = createWrapper(createBalances(11));
    expect(wrapper.get('[data-pager]').attributes('data-pager')).toBe('shown');
  });

  describe('when the balances prop changes after mounting', () => {
    const rowOrder = (): string[] => wrapper.findAll('[data-testid=row-value]').map(el => el.attributes('data-asset') ?? '');

    it('should hold the row order while a price is pending, and re-sort once it lands', async () => {
      set(pendingAssets, new Set(['DAI']));
      wrapper = createWrapper([
        createBalance('ETH', { value: bigNumberify(6) }),
        createBalance('DAI', { value: bigNumberify(3) }),
      ]);
      expect(rowOrder()).toEqual(['ETH', 'DAI']);

      await wrapper.setProps({ balances: [
        createBalance('ETH', { value: bigNumberify(6) }),
        createBalance('DAI', { value: bigNumberify(10) }),
      ] });
      expect(rowOrder()).toEqual(['ETH', 'DAI']);

      set(pendingAssets, new Set());
      await nextTick();
      expect(rowOrder()).toEqual(['DAI', 'ETH']);
    });

    it('should follow the new rows, offering search and a total once they grow past the threshold', async () => {
      wrapper = createWrapper([createBalance('ETH')]);
      expect(wrapper.find('[data-testid=search]').exists()).toBe(false);
      expect(totalValues()).toHaveLength(0);
      expect(wrapper.get('[data-pager]').attributes('data-pager')).toBe('hidden');

      await wrapper.setProps({ balances: createBalances(5) });
      expect(Object.keys(rowValues()).sort()).toEqual(['A0', 'A1', 'A2', 'A3', 'A4']);
      expect(wrapper.find('[data-testid=search]').exists()).toBe(false);
      expect(totals().map(el => el.attributes('data-value'))).toEqual(['30']);

      await wrapper.setProps({ balances: createBalances(12) });
      expect(Object.keys(rowValues())).toHaveLength(12);
      expect(wrapper.find('[data-testid=search]').exists()).toBe(true);
      expect(totals().map(el => el.attributes('data-value'))).toEqual(['72']);
      expect(wrapper.get('[data-pager]').attributes('data-pager')).toBe('shown');
    });

    it('should follow a value change within the same rows', async () => {
      wrapper = createWrapper([createBalance('ETH'), createBalance('DAI')]);

      await wrapper.setProps({ balances: [createBalance('ETH', { value: bigNumberify(100) }), createBalance('DAI')] });

      expect(totals().map(el => el.attributes('data-value'))).toEqual(['106']);
    });

    it('should mark a row pending once its new price is not known', async () => {
      wrapper = createWrapper([createBalance('ETH'), createBalance('DAI')]);
      expect(rowValues()).toEqual({ DAI: 'false', ETH: 'false' });

      set(pendingAssets, new Set(['ETH']));
      await wrapper.setProps({ balances: [createBalance('ETH', { price: bigNumberify(-1), value: Zero }), createBalance('DAI')] });

      expect(rowValues()).toEqual({ DAI: 'false', ETH: 'true' });
    });
  });

  it('should go back to the first page when the search changes', async () => {
    wrapper = createWrapper(createBalances(25));
    wrapper.findComponent(RuiDataTableStub).vm.$emit('update:pagination', { limit: 10, page: 3, total: 25 });
    await nextTick();
    expect(wrapper.get('[data-pager]').attributes('data-page')).toBe('3');

    await wrapper.get('[data-testid=search]').setValue('A1');

    expect(wrapper.get('[data-pager]').attributes('data-page')).toBe('1');
    expect(totalValues()).toHaveLength(0);
  });

  it('should keep the pager when rows fit one page only at a raised limit, so the limit can come back down', async () => {
    wrapper = createWrapper(createBalances(12));
    wrapper.findComponent(RuiDataTableStub).vm.$emit('update:pagination', { limit: 25, page: 1, total: 12 });
    await nextTick();

    expect(wrapper.get('[data-pager]').attributes('data-pager')).toBe('shown');
  });
});
