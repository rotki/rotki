import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import CostBasisMethodSettings from '@/modules/settings/accounting/CostBasisMethodSettings.vue';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

const RuiMenuSelectStub = {
  props: ['modelValue', 'options', 'keyAttr'],
  emits: ['update:model-value'],
  template: `<div>
    <template v-for="item in options" :key="item[keyAttr]">
      <span v-if="item[keyAttr] === modelValue" data-testid="method-selection">
        <slot name="selection" :item="item" />
      </span>
      <button :data-testid="'method-option-' + item[keyAttr]" @click="$emit('update:model-value', item[keyAttr])">
        <slot name="item" :item="item" />
      </button>
    </template>
  </div>`,
};

describe('cost basis method selector', () => {
  it('should offer UK matching with a country label and emit the serialized method', async () => {
    const wrapper = mount(CostBasisMethodSettings, {
      global: {
        stubs: {
          ListItem: { props: ['title', 'subtitle'], template: '<span>{{ title }} {{ subtitle }}</span>' },
          RuiMenuSelect: RuiMenuSelectStub,
        },
      },
      props: { errorMessages: [], franceRequirement: '', label: 'Cost basis', modelValue: CostBasisMethod.FIFO, successMessages: [] },
    });
    expect(wrapper.get('[data-testid=method-selection]').text()).toBe('FIFO');
    const option = wrapper.get('[data-testid=method-option-uk]');
    expect(option.text()).toBe('UK account_settings.cost_basis_method_settings.labels.uk');
    await option.trigger('click');
    expect(wrapper.emitted('update:modelValue')).toEqual([['uk']]);
    await wrapper.setProps({ modelValue: CostBasisMethod.UK });
    expect(wrapper.get('[data-testid=method-selection]').text()).toBe('account_settings.cost_basis_method_settings.labels.uk');
  });
});
