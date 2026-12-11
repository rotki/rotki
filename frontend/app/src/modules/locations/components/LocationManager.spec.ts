import type { useLocationManagement } from '@/modules/locations/use-location-management';
import { createCustomPinia } from '@test/utils/create-pinia';
import { createLocationNode as node } from '@test/utils/location-tree';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { type Pinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import LocationManager from '@/modules/locations/components/LocationManager.vue';
import { useLocationTreeStore } from '@/modules/locations/use-location-tree-store';
import '@test/i18n';

type Management = ReturnType<typeof useLocationManagement>;

const { deleteLocation, editLocation, fetchUsage, onAliasesMounted } = vi.hoisted(() => ({
  deleteLocation: vi.fn<Management['deleteLocation']>(),
  onAliasesMounted: vi.fn<() => void>(),
  editLocation: vi.fn<Management['editLocation']>(),
  fetchUsage: vi.fn<Management['fetchUsage']>(),
}));

vi.mock('@/modules/locations/use-location-management', () => ({
  useLocationManagement: (): Partial<Management> => ({ deleteLocation, editLocation, fetchUsage }),
}));

const { replace, route } = await vi.hoisted(async () => {
  const { reactive } = await import('vue');
  const query: Record<string, string> = {};
  return { replace: vi.fn(), route: reactive({ query }) };
});

vi.mock('vue-router', () => ({
  useRoute: (): unknown => route,
  useRouter: (): Record<string, unknown> => ({ replace }),
}));

describe('locationManager', () => {
  let pinia: Pinia;
  let wrapper: VueWrapper<InstanceType<typeof LocationManager>>;

  function createWrapper(attachTo?: HTMLElement): VueWrapper<InstanceType<typeof LocationManager>> {
    return mount(LocationManager, {
      attachTo,
      global: {
        plugins: [pinia],
        stubs: {
          LocationAliasesCard: { props: ['adding'], setup: (): void => onAliasesMounted(), template: '<div data-testid="location-aliases-stub" :data-adding="adding" />' },
          LocationFormDialog: true,
          LocationIcon: { props: ['item'], template: '<span>{{ item }}</span>' },
          LocationTreeFilter: { name: 'LocationTreeFilter', props: ['name'], template: '<div data-testid="location-tree-filter-stub" />' },
          RuiDataTable: {
            name: 'RuiDataTable',
            props: ['rows', 'pagination', 'globalItemsPerPage', 'itemClass'],
            template: '<div><slot name="toolbar" /><slot name="body.prepend" /><div v-for="row in rows" :key="row.path" data-testid="table-row" :class="itemClass?.(row)"><slot name="item.name" :row="row" /><slot name="item.actions" :row="row" /></div></div>',
          },
          RuiDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /></div>' },
          TablePageLayout: { template: '<div><slot name="buttons" /><slot name="tabs" /><slot /></div>' },
        },
      },
    });
  }

  function row(identifier: string): ReturnType<VueWrapper['findAll']>[number] | undefined {
    return wrapper.findAll('[data-testid=table-row]').find(item => item.find(`[data-location="${identifier}"]`).exists());
  }

  function actionsOf(identifier: string): ReturnType<VueWrapper['findAll']>[number] {
    const tableRow = row(identifier);
    assert(tableRow);
    return tableRow;
  }

  beforeEach(() => {
    pinia = createCustomPinia();
    setActivePinia(pinia);
    vi.clearAllMocks();
    route.query = {};
    replace.mockResolvedValue(undefined);
    useLocationTreeStore().setNodes([
      node('total', null, 'Total'),
      node('banks', 'total', 'Banks'),
      node('custom:ing', 'banks', 'ING', { isBuiltin: false }),
      node('custom:closed', 'banks', 'Closed', { isActive: false, isBuiltin: false }),
    ]);
    editLocation.mockResolvedValue(ok({ location: node('custom:ing', 'banks', 'ING'), newPath: [], oldPath: [] }));
  });

  it('should list the tree without archived locations until asked', async () => {
    wrapper = createWrapper();
    expect(row('custom:ing')).toBeDefined();
    expect(row('custom:closed')).toBeUndefined();
    await wrapper.find('[data-testid=location-manager-show-archived] input').setValue(true);
    expect(row('custom:closed')).toBeDefined();
  });

  it('should show the whole tree on one page without touching the global page size', async () => {
    wrapper = createWrapper();
    const tableProp = (name: string): unknown => Reflect.get(wrapper.findComponent({ name: 'RuiDataTable' }).props(), name);
    expect(tableProp('pagination')).toEqual({ limit: 2, page: 1, total: 2 });
    expect(tableProp('globalItemsPerPage')).toBe(false);

    await wrapper.find('[data-testid=location-manager-show-archived] input').setValue(true);
    expect(tableProp('pagination')).toEqual({ limit: 3, page: 1, total: 3 });
  });

  it('should open the aliases from the url and keep the chosen tab in it', async () => {
    route.query = { tab: 'aliases' };
    wrapper = createWrapper();
    expect(wrapper.find('[data-testid=location-aliases-stub]').exists()).toBe(true);
    expect(wrapper.find('[data-testid=table-row]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=location-manager-add]').text()).toContain('location_manager.aliases.add');

    const locationsTab = wrapper.find('[data-testid=location-manager-tabs]').findAll('button').find(button => button.text() === 'location_manager.tabs.locations');
    assert(locationsTab);
    await locationsTab.trigger('click');
    expect(replace).toHaveBeenCalledExactlyOnceWith({ query: { tab: undefined } });
  });

  it('should open the alias form from a quick-add link to the aliases tab, and keep the tab', async () => {
    route.query = { add: 'true', tab: 'aliases' };
    wrapper = createWrapper();
    await flushPromises();

    expect(replace).toHaveBeenLastCalledWith({ query: expect.objectContaining({ tab: 'aliases' }) });
    expect(wrapper.find('[data-testid=location-aliases-stub]').attributes('data-adding')).toBe('true');
  });

  it('should keep the aliases alive across tab switches, so they load once per visit', async () => {
    route.query = { tab: 'aliases' };
    wrapper = createWrapper();
    route.query = {};
    await nextTick();
    expect(wrapper.find('[data-testid=location-aliases-stub]').exists()).toBe(false);
    route.query = { tab: 'aliases' };
    await nextTick();

    expect(wrapper.find('[data-testid=location-aliases-stub]').exists()).toBe(true);
    expect(onAliasesMounted).toHaveBeenCalledOnce();
  });

  it('should keep a location it just archived listed, so it can be restored in place', async () => {
    wrapper = createWrapper();
    await actionsOf('custom:ing').find('[data-testid=location-toggle-archive]').trigger('click');
    await flushPromises();
    useLocationTreeStore().setNodes(useLocationTreeStore().nodes.map(item => (item.identifier === 'custom:ing' ? { ...item, isActive: false } : item)));
    await flushPromises();

    expect(editLocation).toHaveBeenCalledExactlyOnceWith('custom:ing', { isActive: false });
    expect(row('custom:ing')).toBeDefined();
    expect(row('custom:closed')).toBeUndefined();
  });

  it('should only let custom locations be edited, archived or deleted', () => {
    wrapper = createWrapper();
    expect(actionsOf('banks').find('[data-testid=location-toggle-archive]').exists()).toBe(false);
    expect(actionsOf('custom:ing').find('[data-testid=location-toggle-archive]').exists()).toBe(true);
  });

  it('should show what uses a location instead of deleting it, and archive it from there', async () => {
    fetchUsage.mockResolvedValue(ok({ deletable: false, usage: { history_events: 3 } }));
    wrapper = createWrapper();

    await actionsOf('custom:ing').find('[data-testid=row-delete]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid=location-delete-confirm]').exists()).toBe(false);
    expect(deleteLocation).not.toHaveBeenCalled();
    expect(wrapper.find('[data-testid=location-usage-entry]').text()).toContain('3');
    await wrapper.find('[data-testid=location-usage-archive]').trigger('click');
    expect(editLocation).toHaveBeenCalledExactlyOnceWith('custom:ing', { isActive: false });
  });

  it('should ask in the location\'s own row before deleting it', async () => {
    fetchUsage.mockResolvedValue(ok({ deletable: true, usage: {} }));
    wrapper = createWrapper();

    await actionsOf('custom:ing').find('[data-testid=row-delete]').trigger('click');
    await flushPromises();

    expect(deleteLocation).not.toHaveBeenCalled();
    expect(actionsOf('custom:ing').find('[data-testid=location-delete-confirm]').text()).toContain('location_manager.delete.message::Banks › ING');
    expect(actionsOf('banks').find('[data-testid=location-delete-confirm]').exists()).toBe(false);
  });

  it('should delete an unused location once confirmed', async () => {
    fetchUsage.mockResolvedValue(ok({ deletable: true, usage: {} }));
    deleteLocation.mockResolvedValue(ok(true));
    wrapper = createWrapper();

    await actionsOf('custom:ing').find('[data-testid=row-delete]').trigger('click');
    await flushPromises();
    await wrapper.find('[data-testid=location-delete-confirm] [data-testid=inline-confirm-accept]').trigger('click');
    await flushPromises();

    expect(deleteLocation).toHaveBeenCalledExactlyOnceWith('custom:ing');
    expect(wrapper.find('[data-testid=location-delete-confirm]').exists()).toBe(false);
  });

  it('should drop the question on cancel without deleting', async () => {
    fetchUsage.mockResolvedValue(ok({ deletable: true, usage: {} }));
    wrapper = createWrapper();

    await actionsOf('custom:ing').find('[data-testid=row-delete]').trigger('click');
    await flushPromises();
    await wrapper.find('[data-testid=location-delete-confirm] [data-testid=inline-confirm-cancel]').trigger('click');

    expect(wrapper.find('[data-testid=location-delete-confirm]').exists()).toBe(false);
    expect(deleteLocation).not.toHaveBeenCalled();
  });

  it('should report a failed usage check instead of deleting', async () => {
    fetchUsage.mockResolvedValue(err('offline'));
    wrapper = createWrapper();

    await actionsOf('custom:ing').find('[data-testid=row-delete]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid=location-manager-error]').text()).toContain('offline');
    expect(wrapper.find('[data-testid=location-delete-confirm]').exists()).toBe(false);
  });

  it('should report a refused archive and not keep the location listed as archived', async () => {
    editLocation.mockResolvedValue(err('Location custom:ing has active children. Archive them first'));
    wrapper = createWrapper();

    await actionsOf('custom:ing').find('[data-testid=location-toggle-archive]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid=location-manager-error]').text()).toContain('Location custom:ing has active children. Archive them first');
    useLocationTreeStore().setNodes(useLocationTreeStore().nodes.map(item => (item.identifier === 'custom:ing' ? { ...item, isActive: false } : item)));
    await flushPromises();
    expect(row('custom:ing')).toBeUndefined();
  });

  it('should restore an archived location from its row', async () => {
    wrapper = createWrapper();
    await wrapper.find('[data-testid=location-manager-show-archived] input').setValue(true);

    await actionsOf('custom:closed').find('[data-testid=location-toggle-archive]').trigger('click');
    await flushPromises();

    expect(editLocation).toHaveBeenCalledExactlyOnceWith('custom:closed', { isActive: true });
  });

  it('should report a delete the backend refused after it was confirmed', async () => {
    fetchUsage.mockResolvedValue(ok({ deletable: true, usage: {} }));
    deleteLocation.mockResolvedValue(err('Location custom:ing is still in use'));
    wrapper = createWrapper();

    await actionsOf('custom:ing').find('[data-testid=row-delete]').trigger('click');
    await flushPromises();
    await wrapper.find('[data-testid=location-delete-confirm] [data-testid=inline-confirm-accept]').trigger('click');

    await flushPromises();
    expect(wrapper.find('[data-testid=location-manager-error]').text()).toContain('Location custom:ing is still in use');
  });

  it('should keep the search and the archived switch across a trip to the aliases tab', async () => {
    wrapper = createWrapper();
    wrapper.findComponent({ name: 'LocationTreeFilter' }).vm.$emit('update:name', 'clo');
    await wrapper.find('[data-testid=location-manager-show-archived] input').setValue(true);
    expect(row('custom:closed')).toBeDefined();
    expect(row('custom:ing')).toBeUndefined();

    route.query = { tab: 'aliases' };
    await nextTick();
    expect(wrapper.find('[data-testid=table-row]').exists()).toBe(false);
    route.query = {};
    await nextTick();

    expect(wrapper.findComponent({ name: 'LocationTreeFilter' }).props('name')).toBe('clo');
    const archivedSwitch = wrapper.find('[data-testid=location-manager-show-archived] input');
    assert(archivedSwitch.element instanceof HTMLInputElement);
    expect(archivedSwitch.element.checked).toBe(true);
    expect(row('custom:closed')).toBeDefined();
    expect(row('custom:ing')).toBeUndefined();
  });

  it('should reveal, mark and scroll to a location once the form saves it', async () => {
    useLocationTreeStore().setNodes([
      ...useLocationTreeStore().nodes,
      node('exchanges', 'total', 'Exchanges'),
      node('kraken', 'exchanges', 'Kraken'),
    ]);
    const scrollIntoView = vi.spyOn(Element.prototype, 'scrollIntoView').mockImplementation(() => {});
    wrapper = createWrapper(document.body);
    expect(row('exchanges')).toBeDefined();
    expect(row('kraken')).toBeUndefined();

    wrapper.findComponent({ name: 'LocationFormDialog' }).vm.$emit('saved', 'kraken');
    await flushPromises();

    const revealed = row('kraken');
    assert(revealed);
    expect(revealed.classes()).toContain('bg-rui-primary/8');
    expect(actionsOf('exchanges').classes()).not.toContain('bg-rui-primary/8');
    expect(scrollIntoView).toHaveBeenCalledExactlyOnceWith({ behavior: 'smooth', block: 'center' });
    assert(scrollIntoView.mock.contexts[0] instanceof Element);
    expect(scrollIntoView.mock.contexts[0].getAttribute('data-location')).toBe('kraken');
    wrapper.unmount();
    scrollIntoView.mockRestore();
  });
});
