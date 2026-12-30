import type { useSettingsWriter } from '@/modules/settings/settings-writer';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { ref } from 'vue';
import CostBasisMethodSetting from '@/modules/settings/accounting/CostBasisMethodSetting.vue';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

const currency = ref<string>('EUR');
const method = ref<CostBasisMethod>(CostBasisMethod.FIFO);
const write = vi.fn<ReturnType<typeof useSettingsWriter>['write']>();

vi.mock('@/modules/settings/settings-writer', () => ({ useSettingsWriter: (): { write: typeof write } => ({ write }) }));
vi.mock('@/modules/settings/use-setting', () => ({
  useSetting: (key: string): typeof currency | typeof method => key === 'currencySymbol' ? currency : method,
}));

function mountSetting(): VueWrapper {
  return mount(CostBasisMethodSetting, {
    global: {
      stubs: {
        RuiMenuSelect: {
          emits: ['update:modelValue'],
          props: ['modelValue', 'options', 'disabled', 'errorMessages', 'successMessages'],
          template: `
            <div>
              <span data-testid="method-selection"><slot name="selection" :item="options.find(item => item.identifier === modelValue)" /></span>
              <button
                v-for="item in options"
                :key="item.identifier"
                :data-testid="'method-option-' + item.identifier"
                :disabled="disabled"
                @click="$emit('update:modelValue', item.identifier)"
              >
                <slot name="item" :item="item" />
              </button>
              <span data-testid="method-feedback">{{ [...errorMessages, ...successMessages].join() }}</span>
            </div>`,
        },
      },
    },
  });
}

describe('cost basis method picker', () => {
  beforeEach(() => {
    set(currency, 'EUR');
    set(method, CostBasisMethod.FIFO);
    write.mockReset().mockResolvedValue({ success: true });
  });

  it('should offer the French portfolio method and save its wire value', async () => {
    const wrapper = mountSetting();
    expect(wrapper.get('[data-testid=method-selection]').text()).toBe('FIFO');
    const option = wrapper.get('[data-testid=method-option-france]');
    expect(option.text()).toContain('account_settings.cost_basis_method_settings.labels.france');
    await option.trigger('click');
    await flushPromises();
    expect(write).toHaveBeenCalledWith('costBasisMethod', 'france');
    expect(wrapper.get('[data-testid=method-selection]').text()).toBe('account_settings.cost_basis_method_settings.france');
    expect(wrapper.get('[data-testid=method-feedback]').text()).toContain('account_settings.messages.cost_basis_method.success::account_settings.cost_basis_method_settings.france');
  });

  it('should explain how to enable France before selection and prevent a non-EUR write', async () => {
    set(currency, 'USD');
    const wrapper = mountSetting();
    const option = wrapper.get('[data-testid=method-option-france]');
    expect(option.text()).toContain('account_settings.cost_basis_method_settings.requires_eur');
    await option.trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid=method-feedback]').text()).toBe('account_settings.cost_basis_method_settings.requires_eur');
    expect(write).not.toHaveBeenCalled();
    expect(wrapper.get('[data-testid=method-selection]').text()).toBe('FIFO');
    await wrapper.get('[data-testid=method-option-acb]').trigger('click');
    expect(write).toHaveBeenCalledWith('costBasisMethod', 'acb');
  });

  it('should prevent another selection while a save is pending', async () => {
    let finish: (() => void) | undefined;
    write.mockReturnValueOnce(new Promise((resolve) => {
      finish = (): void => resolve({ success: true });
    }));
    const wrapper = mountSetting();
    await wrapper.get('[data-testid=method-option-france]').trigger('click');
    await flushPromises();
    const other = wrapper.get('[data-testid=method-option-acb]');
    expect(other.attributes('disabled')).toBeDefined();
    assert(finish);
    finish();
    await flushPromises();
    expect(other.attributes('disabled')).toBeUndefined();
  });

  it.each([
    { identifier: 'france', label: 'account_settings.cost_basis_method_settings.france' },
    { identifier: 'acb', label: 'ACB' },
  ])('should restore FIFO and report both the attempted $identifier method and backend rejection', async ({ identifier, label }) => {
    write.mockResolvedValueOnce({ message: 'Could not save settings', success: false });
    const wrapper = mountSetting();
    await wrapper.get(`[data-testid=method-option-${identifier}]`).trigger('click');
    await flushPromises();
    expect(write).toHaveBeenCalledWith('costBasisMethod', identifier);
    expect(wrapper.get('[data-testid=method-selection]').text()).toBe('FIFO');
    expect(wrapper.get('[data-testid=method-feedback]').text()).toBe(`account_settings.messages.cost_basis_method.error::Could not save settings, ${label}`);
  });
});
