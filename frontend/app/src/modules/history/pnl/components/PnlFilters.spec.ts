import type { LocationQuery, Router } from 'vue-router';
import type { FieldDef } from '@/modules/core/table/pill/core/types';
import type { useHistoryDataFetching } from '@/modules/history/use-history-data-fetching';
import { createCustomPinia } from '@test/utils/create-pinia';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, type ComputedRef } from 'vue';
import { toMatchFieldDef } from '@/modules/core/table/pill/core/field-adapter';
import PnlFilters from '@/modules/history/pnl/components/PnlFilters.vue';
import { readPnlFilters } from '@/modules/history/pnl/pnl-filters';

type FilterChoices = Pick<ReturnType<typeof useHistoryDataFetching>, 'fetchAssociatedLocations' | 'fetchLocationLabels'>;

const { fetchAssociatedLocations, fetchLocationLabels, replace, route } = await vi.hoisted(async () => ({
  fetchAssociatedLocations: vi.fn<FilterChoices['fetchAssociatedLocations']>().mockResolvedValue(undefined),
  fetchLocationLabels: vi.fn<FilterChoices['fetchLocationLabels']>().mockResolvedValue(undefined),
  replace: vi.fn<Router['replace']>().mockResolvedValue(undefined),
  route: (await import('vue')).reactive<{ query: LocationQuery }>({ query: {} }),
}));

vi.mock('@/modules/history/use-history-data-fetching', () => ({
  useHistoryDataFetching: (): FilterChoices => ({ fetchAssociatedLocations, fetchLocationLabels }),
}));

vi.mock('vue-router', () => ({
  useRoute: (): typeof route => route,
  useRouter: (): { replace: typeof replace } => ({ replace }),
}));

vi.mock('@/modules/history/events/use-history-event-fields', () => ({
  useHistoryEventFields: (): ComputedRef<FieldDef[]> => computed<FieldDef[]>(() =>
    ['validatorIndices', 'addresses', 'txRefs', 'counterparties'].map(key => toMatchFieldDef({
      key,
      label: key,
      suggest: key === 'counterparties' ? (): string[] => ['gas', 'eth2'] : undefined,
    }))),
}));

function mountFilters(query: LocationQuery): VueWrapper {
  route.query = query;
  return mount(PnlFilters, {
    global: {
      stubs: {
        PillFilterBar: {
          props: ['fields', 'labels', 'matches', 'params'],
          template: `
            <div>
              <button @click="$emit('update:matches', {}); $emit('update:params', {})">{{ matches.counterparties?.join() }} {{ params.locationLabels?.join() }}</button>
              <button data-testid="select-accounts" @click="$emit('update:params', { locationLabels: ['Day, two', 'Coffee'] })">Select accounts</button>
              <span v-for="field in fields" :key="field.key" :data-testid="'filter-' + field.key">{{ field.suggest?.().join() }}</span>
            </div>`,
        },
      },
    },
  });
}

describe('pnlFilters', () => {
  beforeEach(() => {
    fetchAssociatedLocations.mockClear();
    fetchLocationLabels.mockClear();
    replace.mockClear();
  });

  it('should load account and location choices on a direct visit and reuse them when the period changes', async () => {
    mountFilters({ year: '2025' });
    route.query = { year: '2024' };
    await flushPromises();
    expect(fetchLocationLabels).toHaveBeenCalledOnce();
    expect(fetchAssociatedLocations).toHaveBeenCalledOnce();
  });

  it('should settle after restoring a validator in the real pill bar', async () => {
    route.query = {};
    const wrapper = mount(PnlFilters, { global: { plugins: [createCustomPinia()] } });
    route.query = { validatorIndices: '123' };
    await flushPromises();
    expect(wrapper.text()).toContain('123');
    expect(replace).not.toHaveBeenCalled();
  });

  it('should restore protocol and account pills and clear both without losing the year', async () => {
    const wrapper = mountFilters({ counterparties: 'gas', locationLabels: 'alice', year: '2025' });
    expect(wrapper.get('button').text()).toBe('gas alice');
    await wrapper.get('button').trigger('click');
    expect(replace).toHaveBeenCalledWith({ query: { year: '2025' } });
  });

  it('should preserve literal account names through selection, reload and clearing', async () => {
    const wrapper = mountFilters({ year: '2025' });
    await wrapper.get('[data-testid="select-accounts"]').trigger('click');
    const query = { exactLocationLabels: ['Day, two', 'Coffee'], year: '2025' };
    expect(replace).toHaveBeenCalledWith({ query });
    expect(readPnlFilters(query)).toEqual({ locationLabels: ['Day, two', 'Coffee'] });
    expect(readPnlFilters({ locationLabels: 'Day,Coffee' })).toEqual({ locationLabels: ['Day', 'Coffee'] });
    route.query = query;
    await flushPromises();
    await wrapper.get('button').trigger('click');
    expect(replace).toHaveBeenLastCalledWith({ query: { year: '2025' } });
  });

  it.each(['addresses', 'txRefs', 'counterparties'])('should hide Validator when %s is selected', (key) => {
    const wrapper = mountFilters({ [key]: 'gas' });
    expect(wrapper.get('[data-testid="filter-counterparties"]').text()).toBe('gas,eth2');
    expect(wrapper.find('[data-testid="filter-validatorIndices"]').exists()).toBe(false);
  });

  it('should allow ETH2 but exclude transaction filters when a validator is selected', () => {
    const wrapper = mountFilters({ validatorIndices: '123' });
    expect(wrapper.get('[data-testid="filter-counterparties"]').text()).toBe('eth2');
    expect(wrapper.find('[data-testid="filter-addresses"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="filter-txRefs"]').exists()).toBe(false);
    expect(mountFilters({ counterparties: 'eth2' }).find('[data-testid="filter-validatorIndices"]').exists()).toBe(true);
  });

  it('should leave conflicting filters from a saved link visible for correction', () => {
    const wrapper = mountFilters({ addresses: 'alice', validatorIndices: '123' });
    expect(wrapper.find('[data-testid="filter-addresses"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="filter-validatorIndices"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="filter-txRefs"]').exists()).toBe(false);
    expect(replace).not.toHaveBeenCalled();
  });
});
