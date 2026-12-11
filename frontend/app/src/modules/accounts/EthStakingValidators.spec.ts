import type { EthereumValidator } from '@/modules/accounts/blockchain-accounts';
import type { ConfirmQuestion } from '@/modules/shell/components/confirm-question';
import type { NamedFailure } from '@/modules/shell/components/named-failure';
import { bigNumberify, Blockchain } from '@rotki/common';
import { mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, nextTick } from 'vue';
import EthStakingValidators from '@/modules/accounts/EthStakingValidators.vue';

const {
  accountOperation,
  deleteConfirm,
  deleteFailure,
  deleteSelected,
  deleteSelectedConfirm,
  deleteValidator,
  editValidator,
  filters,
  modelSelected,
  refresh,
  rows,
} = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return {
    accountOperation: ref<boolean>(false),
    deleteConfirm: vi.fn<(item: EthereumValidator) => ConfirmQuestion>(item => ({
      confirmLabel: 'Delete',
      message: `remove ${item.index}?`,
      title: 'Delete validator',
      tone: 'error',
    })),
    deleteFailure: ref<NamedFailure>(),
    deleteSelected: vi.fn(),
    deleteSelectedConfirm: vi.fn<(rows: EthereumValidator[], selected: number[]) => ConfirmQuestion | undefined>(
      (_rows, selected) => (selected.length > 0
        ? { confirmLabel: 'Delete', message: `remove ${selected.length} validators?`, title: 'Delete validators', tone: 'error' }
        : undefined),
    ),
    deleteValidator: vi.fn<(item: EthereumValidator) => Promise<void>>(async () => {}),
    editValidator: vi.fn(),
    filters: ref<Record<string, unknown>>({}),
    modelSelected: ref<string[]>([]),
    refresh: vi.fn(),
    rows: ref<{ data: EthereumValidator[]; found: number; limit: number; total: number }>({
      data: [],
      found: 0,
      limit: 10,
      total: 0,
    }),
  };
});

vi.mock('@/modules/staking/eth/use-eth-validator-data', async () => {
  const { computed, ref } = await import('vue');
  return {
    useEthValidatorData: (): Record<string, unknown> => ({
      cols: computed(() => []),
      ethStakingValidators: computed(() => []),
      fields: computed(() => []),
      filters,
      modelSelected,
      pagination: ref({ limit: 10, page: 1, total: 0 }),
      rows: computed(() => rows.value),
      sort: ref([]),
    }),
  };
});

vi.mock('@/modules/staking/eth/use-eth-validator-operations', () => ({
  useEthValidatorOperations: (): Record<string, unknown> => ({
    accountOperation,
    deleteConfirm,
    deleteFailure,
    deleteSelected,
    deleteSelectedConfirm,
    deleteValidator,
    edit: editValidator,
    refresh,
  }),
}));

vi.mock('@/modules/staking/eth/use-eth-validator-utils', async () => {
  const { computed } = await import('vue');
  return {
    useEthValidatorUtils: (): Record<string, unknown> => ({
      getOwnershipPercentage: (): string => '100',
      useTotal: () => computed(() => bigNumberify(0)),
      useTotalAmount: () => computed(() => bigNumberify(0)),
    }),
  };
});

vi.mock('@/modules/core/table/pill/composables/use-pill-bar-labels', () => ({
  usePillBarLabels: (): Record<string, unknown> => ({}),
}));

const ViewsMenuStub = defineComponent({
  emits: ['apply'],
  props: ['fields', 'location', 'state', 'disabled'],
  template: '<div />',
});

/** Renders the row actions, which is where a validator's edit and delete are wired. */
const TableStub = defineComponent({
  props: ['cols', 'rows', 'loading', 'sort', 'pagination', 'modelValue'],
  template: `<div>
    <slot name="toolbar" />
    <slot name="status" />
    <template v-for="row in rows" :key="row.index">
      <slot name="item.actions" :row="row" />
    </template>
  </div>`,
});

const RowActionsStub = defineComponent({
  emits: ['edit-click', 'delete-click'],
  props: ['deleteConfirm', 'disabled', 'editTooltip'],
  template: '<div />',
});

/** Opens through its activator and renders its content only while open, as the real menu does. */
const RuiMenu = {
  name: 'RuiMenu',
  props: ['modelValue'],
  emits: ['update:modelValue'],
  template: `<div>
    <slot name="activator" :attrs="{ onClick: () => $emit('update:modelValue', true) }" />
    <div v-if="modelValue"><slot /></div>
  </div>`,
};

function validator(index: number): EthereumValidator {
  return {
    amount: bigNumberify(32),
    index,
    ownershipPercentage: '100',
    publicKey: `0xabc${index}`,
    status: 'active',
    value: bigNumberify(32),
  };
}

function createWrapper(): VueWrapper<any> {
  return mount(EthStakingValidators, {
    global: {
      stubs: {
        Eth2ValidatorLimitRow: true,
        PillFilterBar: { props: ['matches', 'fields', 'labels'], template: '<div><slot name="views" :disabled="false" /></div>' },
        PillViewsMenu: ViewsMenuStub,
        RowActions: RowActionsStub,
        RowAppend: true,
        RuiDataTable: TableStub,
        RuiMenu,
      },
    },
  });
}

async function createSelectingWrapper(): Promise<VueWrapper<any>> {
  const wrapper = createWrapper();
  await wrapper.find('[data-testid=validators-select]').trigger('click');
  return wrapper;
}

function deleteButton(wrapper: VueWrapper<any>): ReturnType<VueWrapper<any>['find']> {
  return wrapper.find('[data-testid=validators-delete-selected]');
}

describe('ethStakingValidators', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    set(accountOperation, false);
    set(deleteFailure, undefined);
    set(filters, {});
    set(modelSelected, []);
    set(rows, { data: [validator(1), validator(2)], found: 2, limit: 10, total: 2 });
  });

  describe('selection mode', () => {
    it('should show neither checkboxes nor the bulk delete until the user presses select', () => {
      const wrapper = createWrapper();

      expect(wrapper.findComponent(TableStub).props('modelValue')).toBeUndefined();
      expect(deleteButton(wrapper).exists()).toBe(false);
    });

    it('should give the table a selection and offer a disabled delete once select is pressed', async () => {
      const wrapper = await createSelectingWrapper();

      expect(wrapper.findComponent(TableStub).props('modelValue')).toEqual([]);
      expect(deleteButton(wrapper).attributes('disabled')).toBeDefined();
    });

    async function askToDeletePicked(): Promise<VueWrapper<any>> {
      const wrapper = await createSelectingWrapper();
      set(modelSelected, ['1']);
      await nextTick();
      await deleteButton(wrapper).trigger('click');
      return wrapper;
    }

    it('should ask beside the bulk delete, describing the picked validators, before deleting', async () => {
      const wrapper = await askToDeletePicked();

      expect(wrapper.find('[data-testid=inline-confirm]').text()).toContain('remove 1 validators?');
      expect(deleteSelectedConfirm).toHaveBeenCalledWith(get(rows).data, ['1']);
      expect(deleteSelected).not.toHaveBeenCalled();
    });

    /** The selection is a list of keys, so the rows on screen are what resolves it. */
    it('should delete the picked validators out of the rows in view once accepted', async () => {
      const wrapper = await askToDeletePicked();

      await wrapper.find('[data-testid=inline-confirm-accept]').trigger('click');

      expect(deleteSelected).toHaveBeenCalledWith(get(rows).data, ['1']);
    });

    it('should not delete the picked validators when cancelled', async () => {
      const wrapper = await askToDeletePicked();

      await wrapper.find('[data-testid=inline-confirm-cancel]').trigger('click');

      expect(deleteSelected).not.toHaveBeenCalled();
    });

    it('should clear the selection and stay in selection mode', async () => {
      const wrapper = await createSelectingWrapper();
      set(modelSelected, ['1']);
      await nextTick();

      await wrapper.find('[data-testid=table-selection-clear]').trigger('click');

      expect(get(modelSelected)).toEqual([]);
      expect(wrapper.find('[data-testid=table-selection-bar]').exists()).toBe(true);
    });

    it('should drop the selection and the checkboxes on done', async () => {
      const wrapper = await createSelectingWrapper();
      set(modelSelected, ['1']);
      await nextTick();

      await wrapper.find('[data-testid=table-selection-exit]').trigger('click');

      expect(get(modelSelected)).toEqual([]);
      expect(wrapper.findComponent(TableStub).props('modelValue')).toBeUndefined();
      expect(wrapper.find('[data-testid=validators-select]').exists()).toBe(true);
    });
  });

  /**
   * Every pill on this bar is filter-bound, so a saved view is its matches alone and the params
   * side stays empty rather than carrying a shape this table never reads.
   */
  describe('saved views', () => {
    it('should offer the current filters as the view to save', async () => {
      const wrapper = createWrapper();

      set(filters, { status: 'active' });
      await nextTick();

      expect(wrapper.findComponent(ViewsMenuStub).props('state')).toEqual({
        matches: { status: 'active' },
        params: {},
      });
    });

    it('should apply a saved view to the filters', async () => {
      const wrapper = createWrapper();

      wrapper.findComponent(ViewsMenuStub).vm.$emit('apply', { matches: { status: 'exited' }, params: {} });
      await nextTick();

      expect(get(filters)).toEqual({ status: 'exited' });
    });
  });

  describe('a validator row', () => {
    /** The parent opens the dialog, so the row has to hand it a state it can edit. */
    it('should hand the parent an edit state for the validator', async () => {
      editValidator.mockReturnValue({ chain: Blockchain.ETH2, data: {}, mode: 'edit', type: 'validator' });
      const wrapper = createWrapper();

      wrapper.findComponent(RowActionsStub).vm.$emit('edit-click');
      await nextTick();

      expect(editValidator).toHaveBeenCalledWith(validator(1));
      expect(wrapper.emitted('edit')?.at(-1)?.[0]).toEqual({
        chain: Blockchain.ETH2,
        data: {},
        mode: 'edit',
        type: 'validator',
      });
    });

    it('should have its delete button ask about that validator first', () => {
      expect(createWrapper().findComponent(RowActionsStub).props('deleteConfirm')).toEqual({
        confirmLabel: 'Delete',
        message: 'remove 1?',
        title: 'Delete validator',
        tone: 'error',
      });
    });

    it('should delete that validator once the delete is confirmed', async () => {
      const wrapper = createWrapper();

      wrapper.findComponent(RowActionsStub).vm.$emit('delete-click');
      await nextTick();

      expect(deleteValidator).toHaveBeenCalledWith(validator(1));
      expect(deleteSelected).not.toHaveBeenCalled();
    });

    it('should name a failed delete above the table, with no retry of its own', async () => {
      const wrapper = createWrapper();
      expect(wrapper.find('[data-testid=eth-validators-delete-error]').exists()).toBe(false);

      set(deleteFailure, { failure: new Error('backend refused'), title: 'Could not delete' });
      await nextTick();

      const strip = wrapper.find('[data-testid=eth-validators-delete-error]');
      expect(strip.text()).toContain('Could not delete');
      expect(strip.text()).toContain('backend refused');
      expect(strip.find('[data-testid=failure-strip-retry]').exists()).toBe(false);
    });

    /** A row cannot be acted on while another account operation is still running. */
    it('should close off the row while an operation is running', async () => {
      set(accountOperation, true);

      expect(createWrapper().findComponent(RowActionsStub).props('disabled')).toBe(true);
    });
  });

  it('should expose the refresh its parent drives', () => {
    createWrapper().vm.refresh();

    expect(refresh).toHaveBeenCalledTimes(1);
  });
});
