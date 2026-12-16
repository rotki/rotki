import type { MissingPrice } from '@/modules/reports/report-types';
import { createCustomPinia } from '@test/utils/create-pinia';
import { libraryDefaults } from '@test/utils/provide-defaults';
import { mount, type VueWrapper } from '@vue/test-utils';
import flushPromises from 'flush-promises';
import { setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ReportMissingPrices from '@/modules/reports/ReportMissingPrices.vue';

const { push } = vi.hoisted(() => ({ push: vi.fn<(to: unknown) => Promise<void>>() }));

vi.mock('vue-router', async importOriginal => ({
  ...await importOriginal<typeof import('vue-router')>(),
  useRouter: (): object => ({ push }),
}));

vi.mock('@/modules/assets/api/use-asset-prices-api', () => ({
  useAssetPricesApi: (): object => ({ fetchHistoricalPrices: vi.fn().mockResolvedValue([]) }),
}));

const ITEMS: MissingPrice[] = [
  { fromAsset: 'ETH', time: 1700000000, toAsset: 'EUR' },
  { fromAsset: 'BTC', time: 1700100000, toAsset: 'EUR' },
];

describe('modules/reports/ReportMissingPrices', () => {
  beforeEach(() => {
    push.mockReset().mockResolvedValue();
  });

  async function createWrapper(isPinned: boolean): Promise<VueWrapper<InstanceType<typeof ReportMissingPrices>>> {
    const pinia = createCustomPinia();
    setActivePinia(pinia);
    const wrapper = mount(ReportMissingPrices, {
      global: { plugins: [pinia], provide: libraryDefaults, stubs: { AssetDetails: true } },
      props: { isPinned, items: ITEMS },
    });
    await flushPromises();
    return wrapper;
  }

  it.each([
    { isPinned: false, name: 'in the dialog' },
    { isPinned: true, name: 'in the pinned panel' },
  ])('should open the events of the second a price is missing at from its row $name', async ({ isPinned }) => {
    const wrapper = await createWrapper(isPinned);
    const buttons = wrapper.findAll('[data-testid=missing-price-show-event]');
    expect(buttons).toHaveLength(2);

    await buttons[1].trigger('click');

    expect(push).toHaveBeenCalledExactlyOnceWith({
      name: '/history/events/',
      query: {
        fromTimestamp: '1700100000',
        inclusiveEndSecond: 'true',
        toTimestamp: '1700100000',
      },
    });
  });

  it('should pin the list before leaving, so it stays next to the events', async () => {
    const wrapper = await createWrapper(false);
    let pinnedFirst = false;
    push.mockImplementation(async () => {
      pinnedFirst = wrapper.emitted('pin')?.length === 1;
    });

    await wrapper.find('[data-testid=missing-price-show-event]').trigger('click');

    expect(pinnedFirst).toBe(true);
  });
});
