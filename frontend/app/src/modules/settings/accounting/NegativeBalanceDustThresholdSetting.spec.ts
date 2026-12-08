import { mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, type Ref, ref } from 'vue';
import { Defaults } from '@/modules/core/common/defaults';
import NegativeBalanceDustThresholdSetting from '@/modules/settings/accounting/NegativeBalanceDustThresholdSetting.vue';

const { flushMock, useSettingModelMock } = vi.hoisted(() => ({
  flushMock: vi.fn(),
  useSettingModelMock: vi.fn(),
}));
vi.mock('@/modules/settings/use-setting-model', () => ({ useSettingModel: useSettingModelMock }));

const RuiTextFieldStub = {
  inheritAttrs: false,
  props: ['modelValue', 'successMessages', 'errorMessages', 'label', 'hint'],
  emits: ['update:model-value'],
  template: `<div v-bind="$attrs">
    <span class="model">{{ modelValue }}</span>
    <span class="label">{{ label }}</span>
    <span class="hint">{{ hint }}</span>
    <span class="success">{{ successMessages }}</span>
    <span class="error">{{ errorMessages }}</span>
  </div>`,
};

const ResetStub = {
  emits: ['confirm'],
  template: `<button class="reset" @click="$emit('confirm')" />`,
};

describe('negativeBalanceDustThresholdSetting', () => {
  let model: Ref<string>;
  let error: Ref<string>;
  let success: Ref<boolean>;

  function createWrapper(): VueWrapper {
    return mount(NegativeBalanceDustThresholdSetting, {
      global: {
        stubs: { RuiTextField: RuiTextFieldStub, SettingResetConfirmButton: ResetStub },
      },
    });
  }

  beforeEach(() => {
    flushMock.mockClear();
    model = ref<string>(Defaults.NEGATIVE_BALANCE_DUST_THRESHOLD);
    error = ref<string>('');
    success = ref<boolean>(false);
    useSettingModelMock.mockReturnValue({
      error,
      flush: flushMock,
      model,
      pending: ref<boolean>(false),
      success,
    });
  });

  it('should render the current dust threshold without losing precision', () => {
    const wrapper = createWrapper();

    expect(useSettingModelMock).toHaveBeenCalledWith('negativeBalanceDustThreshold', { debounce: 1500 });
    expect(wrapper.find('[data-testid="negative-balance-dust-threshold-input"]').exists()).toBe(true);
    expect(wrapper.find('.model').text()).toBe('0.000000000000000001');
  });

  it.each([
    ['0', '0'],
    ['0e-999999', '0e-999999'],
    ['1', '1'],
    ['1e-18', '1e-18'],
    ['2.5e-76', '2.5e-76'],
    ['1e-78', '1e-78'],
    ['0.000000000001', '0.000000000001'],
    ['0.000001', '0.000001'],
    [' 0.0001 ', ' 0.0001 '],
  ])('should persist valid input %s as %s', async (input, expected) => {
    const wrapper = createWrapper();

    await wrapper.findComponent(RuiTextFieldStub).vm.$emit('update:model-value', input);
    await nextTick();

    expect(get(model)).toBe(expected);
    expect(wrapper.findComponent(RuiTextFieldStub).props('errorMessages')).toStrictEqual([]);
  });

  it.each([
    ['', 'settings.validation.decimal.non_empty'],
    ['-1', 'settings.validation.decimal.min'],
    ['-0.000000000000000001', 'settings.validation.decimal.min'],
    ['-0', 'settings.validation.decimal.min'],
    ['1.000000000000000001', 'settings.validation.decimal.max'],
    ['2', 'settings.validation.decimal.max'],
    ['1e1000000', 'settings.validation.decimal.max'],
    ['1e-79', 'settings.validation.decimal.max_decimal_places'],
    ['2.5e-78', 'settings.validation.decimal.max_decimal_places'],
    ['1e-999999', 'settings.validation.decimal.max_decimal_places'],
    ['1e-99999999999', 'settings.validation.decimal.max_decimal_places'],
    ['abc', 'settings.validation.decimal.invalid'],
    ['NaN', 'settings.validation.decimal.invalid'],
    ['Infinity', 'settings.validation.decimal.invalid'],
  ])('should reject invalid input %s with %s without updating the setting', async (input, expectedError) => {
    const wrapper = createWrapper();

    await wrapper.findComponent(RuiTextFieldStub).vm.$emit('update:model-value', input);
    await nextTick();

    expect(get(model)).toBe(Defaults.NEGATIVE_BALANCE_DUST_THRESHOLD);
    expect(wrapper.find('.error').text()).toContain(expectedError);
  });

  it('should reset to the default threshold and flush immediately', async () => {
    set(model, '0');
    const wrapper = createWrapper();

    await wrapper.find('.reset').trigger('click');
    await nextTick();

    expect(get(model)).toBe(Defaults.NEGATIVE_BALANCE_DUST_THRESHOLD);
    expect(flushMock).toHaveBeenCalledOnce();
  });

  it('should display success and error write feedback messages', async () => {
    const wrapper = createWrapper();

    set(success, true);
    await nextTick();
    expect(wrapper.find('.success').text()).toContain('account_settings.messages.negative_balance_dust_threshold.success');

    set(error, 'Invalid value');
    await nextTick();
    expect(wrapper.find('.error').text()).toBe(
      'settings.not_saved: account_settings.messages.negative_balance_dust_threshold.error: Invalid value',
    );
  });
});
