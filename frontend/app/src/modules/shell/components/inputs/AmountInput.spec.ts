import { createCustomPinia } from '@test/utils/create-pinia';
import { type ComponentMountingOptions, mount, type VueWrapper } from '@vue/test-utils';
import { type Pinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import { PrivacyMode } from '@/modules/session/types';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import AmountInput from '@/modules/shell/components/inputs/AmountInput.vue';

vi.mock('@/modules/settings/api/use-settings-api', (): Record<string, unknown> => ({
  useSettingsApi: vi.fn().mockReturnValue({
    setSettings: vi.fn().mockReturnValue({
      other: {
        frontendSettings: {
          thousandSeparator: ',',
          decimalSeparator: '.',
        },
      },
    }),
  }),
}));

describe('amount-input', () => {
  let wrapper: VueWrapper<InstanceType<typeof AmountInput>>;
  let store: ReturnType<typeof useSettingsRepo>;
  let pinia: Pinia;

  beforeEach((): void => {
    pinia = createCustomPinia();
    setActivePinia(pinia);
  });

  afterEach((): void => {
    wrapper.unmount();
  });

  const createWrapper = (options: ComponentMountingOptions<typeof AmountInput>): VueWrapper<InstanceType<typeof AmountInput>> =>
    mount(AmountInput, {
      global: {
        plugins: [pinia],
      },
      ...options,
    });

  it('should format the numbers', async () => {
    wrapper = createWrapper({
      props: {
        modelValue: '',
      },
    });
    await nextTick();

    await wrapper.find('input').setValue('100000');
    await nextTick();

    expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('100,000');

    expect(wrapper.emitted()).toHaveProperty('update:modelValue');
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['100000']);
  });

  it('should use prop value', async () => {
    wrapper = createWrapper({
      props: { modelValue: '500000' },
    });
    await nextTick();

    expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('500,000');

    await wrapper.setProps({ modelValue: '100000.123' });
    await nextTick();

    expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('100,000.123');
  });

  it('should works with different thousandSeparator and decimalSeparator', async () => {
    store = useSettingsRepo(pinia);

    store.updateFrontend({
      thousandSeparator: '.',
      decimalSeparator: ',',
    });

    wrapper = createWrapper({
      props: { modelValue: '500000' },
    });
    await nextTick();

    expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('500.000');

    await wrapper.setProps({ modelValue: '100000.123' });
    await nextTick();

    expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('100.000,123');

    await wrapper.find('input').setValue('');
    await nextTick();

    expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('');

    await wrapper.find('input').setValue('500000.123');
    await nextTick();

    expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('500.000,123');

    expect(wrapper.emitted()).toHaveProperty('update:modelValue');
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['500000.123']);
  });

  it('should remove leading zeros', async () => {
    wrapper = createWrapper({
      props: { modelValue: '' },
    });
    await nextTick();

    await wrapper.setProps({ modelValue: '0123' });
    await nextTick();

    expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('123');

    expect(wrapper.emitted()).toHaveProperty('update:modelValue');
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['123']);
  });

  it('should emit correct value', async () => {
    wrapper = createWrapper({
      props: { modelValue: '' },
    });
    await nextTick();

    await wrapper.find('input').setValue('100000');
    await nextTick();

    expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('100,000');

    expect(wrapper.emitted()).toHaveProperty('update:modelValue');
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['100000']);

    await wrapper.find('input').setValue('');
    await nextTick();

    expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('');

    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['']);

    await wrapper.find('input').setValue('5555abcde');
    await nextTick();

    expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('5,555');

    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['5555']);
  });

  describe('sensitive amounts', () => {
    const BLUR = '[&_input:not(:focus)]:blur';

    it.each([
      { name: 'scramble is on', scrambleData: true, privacyMode: PrivacyMode.NORMAL },
      { name: 'semi-private mode is on', scrambleData: false, privacyMode: PrivacyMode.SEMI_PRIVATE },
      { name: 'private mode is on', scrambleData: false, privacyMode: PrivacyMode.PRIVATE },
    ])('should blur a sensitive amount until it is focused when $name', ({ privacyMode, scrambleData }) => {
      useSettingsRepo(pinia).updateFrontend({ privacyMode, scrambleData });

      wrapper = createWrapper({ props: { modelValue: '500', sensitive: true } });

      expect(wrapper.classes()).toContain(BLUR);
      expect(wrapper.find<HTMLInputElement>('input').element.value).toBe('500');
    });

    it('should blur a sensitive raw input only while amounts are scrambled', async () => {
      const store = useSettingsRepo(pinia);
      store.updateFrontend({ privacyMode: PrivacyMode.NORMAL, scrambleData: true });

      wrapper = createWrapper({ props: { modelValue: '500', rawInput: true, sensitive: true } });

      expect(wrapper.find('input').classes()).toContain('not-focus:blur');

      store.updateFrontend({ scrambleData: false });
      await nextTick();

      expect(wrapper.find('input').classes()).not.toContain('not-focus:blur');
    });

    it('should not blur a sensitive amount when nothing is hidden', () => {
      useSettingsRepo(pinia).updateFrontend({ privacyMode: PrivacyMode.NORMAL, scrambleData: false });

      wrapper = createWrapper({ props: { modelValue: '500', sensitive: true } });

      expect(wrapper.classes()).not.toContain(BLUR);
    });

    it('should not blur an amount that is not sensitive', () => {
      useSettingsRepo(pinia).updateFrontend({ privacyMode: PrivacyMode.PRIVATE, scrambleData: true });

      wrapper = createWrapper({ props: { modelValue: '500' } });

      expect(wrapper.classes()).not.toContain(BLUR);
    });
  });
});
