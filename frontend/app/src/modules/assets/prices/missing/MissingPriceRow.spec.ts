import type { ActionStatus } from '@/modules/core/common/action';
import { libraryDefaults } from '@test/utils/provide-defaults';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import MissingPriceRow from '@/modules/assets/prices/missing/MissingPriceRow.vue';

const excludeFromValuation = vi.fn<(asset: string) => Promise<ActionStatus>>();
const ignoreAsset = vi.fn<(assets: string[] | string) => Promise<ActionStatus>>();

vi.mock('@/modules/assets/use-valuation-exclusion-operations', () => ({
  useValuationExclusionOperations: (): Record<string, unknown> => ({ excludeFromValuation }),
}));

vi.mock('@/modules/assets/use-ignored-asset-operations', () => ({
  useIgnoredAssetOperations: (): Record<string, unknown> => ({ ignoreAsset }),
}));

vi.mock('@/modules/assets/use-asset-info-retrieval', () => ({
  useAssetInfoRetrieval: (): Record<string, unknown> => ({ getAssetField: (): string => 'NOTE' }),
}));

/** Opens through its activator and renders its content only while open, as the real menu does. */
const RuiMenu = {
  emits: ['update:modelValue'],
  name: 'RuiMenu',
  props: ['modelValue'],
  template: `<div>
    <slot name="activator" :attrs="{ onClick: () => $emit('update:modelValue', true) }" />
    <div v-if="modelValue"><slot /></div>
  </div>`,
};

function createWrapper(): VueWrapper<InstanceType<typeof MissingPriceRow>> {
  return mount(MissingPriceRow, {
    global: {
      provide: libraryDefaults,
      stubs: {
        AssetDetails: { props: ['asset'], template: '<div class="asset">{{ asset }}</div>' },
        RuiMenu,
      },
    },
    props: { asset: 'eip155:1/erc20:0xCFEAead4947f0705A14ec42aC3D44129E1Ef3eD5' },
  });
}

describe('modules/assets/prices/missing/MissingPriceRow', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    excludeFromValuation.mockReset().mockResolvedValue({ success: true });
    ignoreAsset.mockReset().mockResolvedValue({ success: true });
  });

  it('should emit add-price with the asset', async () => {
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=missing-price-add]').trigger('click');

    expect(wrapper.emitted('add-price')).toEqual([['eip155:1/erc20:0xCFEAead4947f0705A14ec42aC3D44129E1Ef3eD5']]);
  });

  it('should explain what exclusion keeps and exclude the asset only once confirmed', async () => {
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=missing-price-exclude]').trigger('click');

    expect(wrapper.find('[data-testid=inline-confirm]').text()).toContain('missing_prices_dialog.exclude.confirm_title::NOTE');
    expect(wrapper.find('[data-testid=inline-confirm]').text()).toContain('missing_prices_dialog.exclude.confirm_message::NOTE');
    expect(wrapper.find('[data-testid=inline-confirm-accept]').text()).toBe('missing_prices_dialog.exclude.confirm_label');
    expect(wrapper.find('[data-testid=missing-price-exclude]').attributes('aria-label')).toBe('missing_prices_dialog.exclude.label');
    expect(excludeFromValuation).not.toHaveBeenCalled();

    await wrapper.find('[data-testid=inline-confirm-accept]').trigger('click');
    await flushPromises();

    expect(excludeFromValuation).toHaveBeenCalledExactlyOnceWith('eip155:1/erc20:0xCFEAead4947f0705A14ec42aC3D44129E1Ef3eD5');
    expect(ignoreAsset).not.toHaveBeenCalled();
    expect(wrapper.find('[data-testid=missing-price-error]').exists()).toBe(false);
  });

  it('should show a failed exclusion on the row and enable its actions again', async () => {
    excludeFromValuation.mockResolvedValue({ message: 'backend down', success: false });
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=missing-price-exclude]').trigger('click');
    await wrapper.find('[data-testid=inline-confirm-accept]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid=missing-price-error]').text()).toBe('missing_prices_dialog.exclude.error::backend down');
    expect(wrapper.find('[data-testid=missing-price-add]').attributes('disabled')).toBeUndefined();
  });

  it('should warn that ignoring changes accounting and ignore the asset only once confirmed', async () => {
    const wrapper = createWrapper();

    await wrapper.find('[data-testid=missing-price-ignore]').trigger('click');

    expect(wrapper.find('[data-testid=inline-confirm]').text()).toContain('missing_prices_dialog.ignore.confirm_message::NOTE');
    expect(ignoreAsset).not.toHaveBeenCalled();

    await wrapper.find('[data-testid=inline-confirm-accept]').trigger('click');
    await flushPromises();

    expect(ignoreAsset).toHaveBeenCalledExactlyOnceWith('eip155:1/erc20:0xCFEAead4947f0705A14ec42aC3D44129E1Ef3eD5');
    expect(excludeFromValuation).not.toHaveBeenCalled();
  });
});
