import type { LocationQuery } from 'vue-router';
import { mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ref, type Ref } from 'vue';
import GroupedImport from '@/modules/user-data/GroupedImport.vue';
import '@test/i18n';

const route = ref<{ query: LocationQuery }>({ query: {} });

vi.mock('vue-router', () => ({
  useRoute: (): Ref<{ query: LocationQuery }> => route,
}));

describe('grouped-import', () => {
  let wrapper: VueWrapper<InstanceType<typeof GroupedImport>>;

  afterEach(() => {
    wrapper?.unmount();
    set(route, { query: {} });
  });

  it('should render the selected explorer source on the first render of a direct link', () => {
    set(route, { query: { source: 'evm_transactions' } });
    wrapper = mount(GroupedImport, {
      global: {
        stubs: {
          RuiAutoComplete: {
            props: ['modelValue'],
            template: '<div><slot name="selection" :item="modelValue" /></div>',
          },
        },
      },
    });

    expect(wrapper.get('[data-testid="import-source-select"]').text()).toContain('import_data.evm.name');
  });

  it('should find the EVM source by explorer name without losing other source matches', async () => {
    wrapper = mount(GroupedImport, {
      global: {
        stubs: {
          RuiAutoComplete: {
            data: (): { query: string } => ({ query: '' }),
            props: ['filter', 'options'],
            template: `
              <div>
                <input v-model="query" data-testid="source-search" />
                <span data-testid="matches">{{ options.filter(option => filter(option, query)).map(option => option.key).join(',') }}</span>
              </div>
            `,
          },
        },
      },
    });

    for (const [query, match] of [
      ['Etherscan', 'evm_transactions'],
      ['baseSCAN', 'evm_transactions'],
      ['Blockscout', 'evm_transactions'],
      ['binance', 'binance'],
    ]) {
      await wrapper.get('[data-testid="source-search"]').setValue(query);
      expect(wrapper.get('[data-testid="matches"]').text()).toBe(match);
    }
  });

  it('should preselect the source from the route query', () => {
    set(route, { query: { source: 'binance' } });
    wrapper = mount(GroupedImport, {
      global: {
        stubs: {
          RuiAutoComplete: {
            props: ['modelValue'],
            template: '<div><span data-testid="selected-source">{{ modelValue?.key }}</span></div>',
          },
        },
      },
    });

    expect(wrapper.find('[data-testid="selected-source"]').text()).toBe('binance');
  });
});
