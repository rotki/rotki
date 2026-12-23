import { mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, type Ref, ref } from 'vue';
import LiquidityPoolProfitMethodSetting from '@/modules/settings/accounting/LiquidityPoolProfitMethodSetting.vue';
import { LiquidityPoolProfitCalculationMethod } from '@/modules/settings/types/user-settings';
import { createRuiPlugin } from '@/plugins/rui';

const { useSettingModelMock } = vi.hoisted(() => ({ useSettingModelMock: vi.fn() }));
vi.mock('@/modules/settings/use-setting-model', () => ({ useSettingModel: useSettingModelMock }));

describe('liquidityPoolProfitMethodSetting', () => {
  let model: Ref<LiquidityPoolProfitCalculationMethod>;
  let error: Ref<string>;
  let success: Ref<boolean>;

  function createWrapper(): VueWrapper {
    return mount(LiquidityPoolProfitMethodSetting, { global: { plugins: [createRuiPlugin({})] } });
  }

  beforeEach(() => {
    model = ref<LiquidityPoolProfitCalculationMethod>(LiquidityPoolProfitCalculationMethod.VALUE);
    error = ref<string>('');
    success = ref<boolean>(false);
    useSettingModelMock.mockReturnValue({ error, flush: vi.fn(), model, pending: ref<boolean>(false), success });
  });

  it('should offer every method with an explanation', () => {
    const wrapper = createWrapper();
    expect(useSettingModelMock).toHaveBeenCalledWith('lpProfitCalculationMethod', expect.anything());
    const methods = Object.values(LiquidityPoolProfitCalculationMethod);
    expect(wrapper.findAll('input[type=radio]').map(input => input.attributes('value')).sort()).toEqual([...methods].sort());
    methods.forEach((method) => {
      expect(wrapper.text()).toContain(`lp_profit_method_settings.labels.${method}`);
      expect(wrapper.text()).toContain(`lp_profit_method_settings.descriptions.${method}`);
    });
  });

  it('should save the picked method', async () => {
    const wrapper = createWrapper();
    await wrapper.get('input[value=hybrid]').setValue();
    expect(get(model)).toBe(LiquidityPoolProfitCalculationMethod.HYBRID);
  });

  it('should show whether the change was saved', async () => {
    const wrapper = createWrapper();
    set(success, true);
    await nextTick();
    expect(wrapper.text()).toContain('lp_profit_calculation_method.success');
    set(error, 'Backend down');
    await nextTick();
    expect(wrapper.text()).toContain('lp_profit_calculation_method.error: Backend down');
  });
});
