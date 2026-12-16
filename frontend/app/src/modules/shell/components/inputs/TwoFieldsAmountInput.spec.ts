import { createCustomPinia } from '@test/utils/create-pinia';
import { mount, type VueWrapper } from '@vue/test-utils';
import { type Pinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import TwoFieldsAmountInput from '@/modules/shell/components/inputs/TwoFieldsAmountInput.vue';

describe('two-fields-amount-input', () => {
  let wrapper: VueWrapper<InstanceType<typeof TwoFieldsAmountInput>>;
  let pinia: Pinia;

  beforeEach(() => {
    pinia = createCustomPinia();
    setActivePinia(pinia);
  });

  afterEach(() => {
    wrapper?.unmount();
  });

  function createWrapper(sensitive: boolean = false): VueWrapper<InstanceType<typeof TwoFieldsAmountInput>> {
    return mount(TwoFieldsAmountInput, {
      global: {
        plugins: [pinia],
        stubs: {
          AmountInput: {
            methods: { focus: (): void => {} },
            name: 'AmountInput',
            props: { modelValue: String, label: String, hint: String, sensitive: Boolean },
            template: '<div><input :value="modelValue" /><slot name="hint" /></div>',
          },
        },
      },
      props: {
        'label': { primary: 'Price', secondary: 'Value' },
        'onUpdate:reversed': async (reversed: boolean) => wrapper.setProps({ reversed }),
        'primaryValue': '2',
        'reversed': false,
        'secondaryValue': '20',
        sensitive,
      },
    });
  }

  function toggleButton(text: string): ReturnType<VueWrapper['find']> {
    const button = wrapper.findAll('[data-testid=grouped-amount-input-swap] button').find(item => item.text().includes(text));
    if (!button)
      throw new Error(`no ${text} button`);
    return button;
  }

  it('should switch to entering the value and back', async () => {
    wrapper = createWrapper();

    await toggleButton('common.value').trigger('click');

    expect(wrapper.emitted('update:reversed')?.at(-1)).toEqual([true]);
    expect(wrapper.findComponent({ name: 'AmountInput' }).props('label')).toBe('Value');
    expect(wrapper.findComponent({ name: 'AmountInput' }).props('hint')).toBe('Price: 2');

    await toggleButton('common.price').trigger('click');

    expect(wrapper.emitted('update:reversed')?.at(-1)).toEqual([false]);
    expect(wrapper.findComponent({ name: 'AmountInput' }).props('label')).toBe('Price');
  });

  it('should hide only the value, whichever figure is entered, when amounts are scrambled', async () => {
    useSettingsRepo(pinia).updateFrontend({ scrambleData: true });
    wrapper = createWrapper(true);

    expect(wrapper.findComponent({ name: 'AmountInput' }).props('sensitive')).toBe(false);
    expect(wrapper.find('[data-testid=blurred-hint]').text()).toBe('20');

    await toggleButton('common.value').trigger('click');

    expect(wrapper.findComponent({ name: 'AmountInput' }).props('sensitive')).toBe(true);
    expect(wrapper.find('[data-testid=blurred-hint]').exists()).toBe(false);
  });

  it('should show the value in the hint when amounts are not scrambled', () => {
    useSettingsRepo(pinia).updateFrontend({ scrambleData: false });
    wrapper = createWrapper(true);

    expect(wrapper.find('[data-testid=blurred-hint]').exists()).toBe(false);
    expect(wrapper.findComponent({ name: 'AmountInput' }).props('hint')).toBe('Value: 20');
  });

  it('should keep the value readable when it is not sensitive, even when amounts are scrambled', async () => {
    useSettingsRepo(pinia).updateFrontend({ scrambleData: true });
    wrapper = createWrapper();

    expect(wrapper.find('[data-testid=blurred-hint]').exists()).toBe(false);
    expect(wrapper.findComponent({ name: 'AmountInput' }).props('hint')).toBe('Value: 20');

    await toggleButton('common.value').trigger('click');

    expect(wrapper.findComponent({ name: 'AmountInput' }).props('sensitive')).toBe(false);
  });
});
