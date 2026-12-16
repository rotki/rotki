import { bigNumberify } from '@rotki/common';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import HistoricalBalancesBuckets from '@/modules/statistics/historical-balances/components/HistoricalBalancesBuckets.vue';
import HistoricalBalancesTable from '@/modules/statistics/historical-balances/components/HistoricalBalancesTable.vue';
import { HistoricalBalancesMode, toViewRows } from '@/modules/statistics/historical-balances/historical-balances-view';
import { type HistoricalAssetRow, PriceStatus } from '@/modules/statistics/historical-balances/use-historical-balance-values';
import { createRuiPlugin } from '@/plugins/rui';

function row(asset: string, amount: string, value?: string, unpriced: PriceStatus = PriceStatus.PENDING): HistoricalAssetRow {
  return {
    amount: bigNumberify(amount),
    asset,
    buckets: [{ amount: bigNumberify(amount), location: 'ethereum', locationLabel: '0xA', protocol: null }],
    price: value ? bigNumberify(value).div(amount) : undefined,
    priceStatus: value ? PriceStatus.PRICED : unpriced,
    value: value ? bigNumberify(value) : undefined,
  };
}

/** USDC on two chains, with the mainnet token as the collection's main asset. */
const collectionLookup = {
  collectionOf: (asset: string): string | undefined => (asset.startsWith('USDC') ? 'usdc' : undefined),
  mainAssetOf: (): string => 'USDC-mainnet',
};

function createWrapper(
  assets: HistoricalAssetRow[],
  mode: HistoricalBalancesMode = HistoricalBalancesMode.FLAT,
  options: { filtered?: boolean; processingRequired?: boolean } = {},
): VueWrapper<InstanceType<typeof HistoricalBalancesTable>> {
  const rows = toViewRows(assets, mode, collectionLookup);
  return mount(HistoricalBalancesTable, {
    global: {
      plugins: [createPinia(), createRuiPlugin({})],
      stubs: {
        AssetDetails: true,
        FiatDisplay: true,
        HistoricalBalancesBuckets: true,
        ValueDisplay: true,
      },
    },
    props: {
      filtered: options.filtered,
      processingRequired: options.processingRequired,
      rows,
    },
  });
}

function assetOrder(wrapper: VueWrapper): string[] {
  return wrapper.findAllComponents(AssetDetails).map(details => String(details.props('asset')));
}

describe('historical balances table', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should order assets by value, with still-unpriced ones last by amount', () => {
    const wrapper = createWrapper([
      row('DAI', '10', '10'),
      row('PEPE', '5'),
      row('ETH', '1', '2000'),
      row('SHIB', '900'),
    ]);

    expect(assetOrder(wrapper)).toEqual(['ETH', 'DAI', 'SHIB', 'PEPE']);
  });

  it('should put spam below everything, however large its amount', () => {
    const wrapper = createWrapper([
      row('MONONOKE', '1800000000000000', undefined, PriceStatus.SPAM),
      row('RARE', '5', undefined, PriceStatus.MISSING),
      row('DAI', '10', '10'),
    ]);

    expect(assetOrder(wrapper)).toEqual(['DAI', 'RARE', 'MONONOKE']);
  });

  it('should show an asset\'s buckets at its price when it is expanded', async () => {
    const wrapper = createWrapper([row('ETH', '1', '2000')]);

    expect(wrapper.findComponent(HistoricalBalancesBuckets).exists()).toBe(false);

    await wrapper.find('tbody button').trigger('click');

    const buckets = wrapper.findComponent(HistoricalBalancesBuckets);
    expect(buckets.exists()).toBe(true);
    expect(buckets.props('buckets').map(({ value }) => value?.toString())).toEqual(['2000']);
    expect(buckets.props('showAsset')).toBe(false);
  });

  it('should name a collection row as the collection, and its buckets by member asset', async () => {
    const wrapper = createWrapper([row('USDC-mainnet', '100', '100'), row('USDC-arbitrum', '50', '50')], HistoricalBalancesMode.COLLECTION);

    const details = wrapper.findAllComponents(AssetDetails);
    expect(details).toHaveLength(1);
    expect(details[0].props('asset')).toBe('USDC-mainnet');
    expect(details[0].props('resolution')).toEqual({ isCollectionParent: true });

    await wrapper.find('tbody button').trigger('click');

    const buckets = wrapper.findComponent(HistoricalBalancesBuckets);
    expect(buckets.props('showAsset')).toBe(true);
    expect(buckets.props('buckets').map(({ asset }) => asset)).toEqual(['USDC-mainnet', 'USDC-arbitrum']);
  });

  it('should flag a collection valued from only some of its members', () => {
    const wrapper = createWrapper([row('USDC-mainnet', '100', '100'), row('USDC-arbitrum', '50', undefined, PriceStatus.MISSING)], HistoricalBalancesMode.COLLECTION);

    expect(wrapper.find('[data-testid=historical-balances-partial]').exists()).toBe(true);
  });

  it('should say there were no balances on a processed empty day', () => {
    const wrapper = createWrapper([]);

    expect(wrapper.get('tbody').text()).toBe('historical_balances.empty');
    expect(wrapper.find('[data-testid=historical-balances-table-provisional]').exists()).toBe(false);
  });

  it('should not claim there were no balances when events are still unprocessed', () => {
    const wrapper = createWrapper([], HistoricalBalancesMode.FLAT, { processingRequired: true });

    expect(wrapper.get('tbody').text()).toBe('historical_balances.empty_unprocessed');
    expect(wrapper.find('[data-testid=historical-balances-table-provisional]').exists()).toBe(false);
  });

  it('should label existing rows as provisional while processing is required', () => {
    const wrapper = createWrapper([row('ETH', '1', '2000')], HistoricalBalancesMode.FLAT, { processingRequired: true });

    expect(wrapper.get('[data-testid=historical-balances-table-provisional]').text()).toContain('historical_balances.provisional.table_notice');
    expect(assetOrder(wrapper)).toEqual(['ETH']);
  });

  it('should not show the provisional notice when processing is complete', () => {
    const wrapper = createWrapper([row('ETH', '1', '2000')], HistoricalBalancesMode.FLAT, { processingRequired: false });

    expect(wrapper.find('[data-testid=historical-balances-table-provisional]').exists()).toBe(false);
  });

  it('should say nothing matched when a filter emptied the table', () => {
    const wrapper = createWrapper([], HistoricalBalancesMode.FLAT, { filtered: true });

    expect(wrapper.get('tbody').text()).toBe('historical_balances.empty_filtered');
  });

  it('should still say nothing matched when a filter empties a table with unprocessed events', () => {
    const wrapper = createWrapper([], HistoricalBalancesMode.FLAT, { filtered: true, processingRequired: true });

    expect(wrapper.get('tbody').text()).toBe('historical_balances.empty_filtered');
    expect(wrapper.find('[data-testid=historical-balances-table-provisional]').exists()).toBe(false);
  });
});
