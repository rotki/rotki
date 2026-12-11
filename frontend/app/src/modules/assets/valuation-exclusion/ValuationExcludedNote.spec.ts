import type { ActionStatus } from '@/modules/core/common/action';
import { libraryDefaults } from '@test/utils/provide-defaults';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import ValuationExcludedNote from '@/modules/assets/valuation-exclusion/ValuationExcludedNote.vue';

const includeInValuation = vi.fn<(asset: string) => Promise<ActionStatus>>();

vi.mock('@/modules/assets/use-valuation-exclusion-operations', () => ({
  useValuationExclusionOperations: (): Record<string, unknown> => ({ includeInValuation }),
}));

function createWrapper(): VueWrapper<InstanceType<typeof ValuationExcludedNote>> {
  return mount(ValuationExcludedNote, {
    global: {
      provide: libraryDefaults,
      stubs: {
        AssetDetails: { props: ['asset'], template: '<div class="asset">{{ asset }}</div>' },
        RuiCard: { template: '<div><slot name="header" /><slot /><slot name="footer" /></div>' },
        RuiDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' },
      },
    },
  });
}

describe('modules/assets/valuation-exclusion/ValuationExcludedNote', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    includeInValuation.mockReset().mockImplementation(async (asset) => {
      const store = useAssetsStore();
      store.valuationExcludedAssets = store.valuationExcludedAssets.filter(excluded => excluded !== asset);
      return { success: true };
    });
  });

  it('should render nothing while no asset is excluded', () => {
    const wrapper = createWrapper();

    expect(wrapper.find('[data-testid=valuation-excluded-note]').exists()).toBe(false);
  });

  it('should say how many assets are left out of the totals', () => {
    useAssetsStore().valuationExcludedAssets = ['NOTE', 'PRIME'];
    const wrapper = createWrapper();

    expect(wrapper.find('[data-testid=valuation-excluded-note]').text()).toContain('valuation_exclusion.note::2');
    expect(wrapper.find('[data-testid=valuation-excluded-dialog]').exists()).toBe(false);
  });

  it('should list the excluded assets and include one again, closing for good once none is left', async () => {
    useAssetsStore().valuationExcludedAssets = ['NOTE', 'PRIME'];
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=valuation-excluded-manage]').trigger('click');
    expect(wrapper.findAll('.asset').map(asset => asset.text())).toEqual(['NOTE', 'PRIME']);

    await wrapper.findAll('[data-testid=valuation-excluded-include]')[0].trigger('click');
    await flushPromises();

    expect(includeInValuation).toHaveBeenCalledExactlyOnceWith('NOTE');
    expect(wrapper.findAll('.asset').map(asset => asset.text())).toEqual(['PRIME']);
    expect(wrapper.find('[data-testid=valuation-excluded-note]').text()).toContain('valuation_exclusion.note::1');

    await wrapper.find('[data-testid=valuation-excluded-include]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid=valuation-excluded-note]').exists()).toBe(false);

    useAssetsStore().valuationExcludedAssets = ['TREE'];
    await flushPromises();

    expect(wrapper.find('[data-testid=valuation-excluded-note]').exists()).toBe(true);
    expect(wrapper.find('[data-testid=valuation-excluded-dialog]').exists()).toBe(false);
  });

  it('should keep the asset listed and show the failure on its row', async () => {
    includeInValuation.mockResolvedValue({ message: 'backend down', success: false });
    useAssetsStore().valuationExcludedAssets = ['NOTE'];
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=valuation-excluded-manage]').trigger('click');
    await wrapper.find('[data-testid=valuation-excluded-include]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid=valuation-excluded-error]').text()).toBe('valuation_exclusion.include_error::backend down');
    expect(wrapper.findAll('.asset').map(asset => asset.text())).toEqual(['NOTE']);
  });
});
