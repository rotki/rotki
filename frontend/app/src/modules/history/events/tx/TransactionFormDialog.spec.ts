import type { useHistoryTransactions } from '@/modules/history/events/tx/use-history-transactions';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiValidationError } from '@/modules/core/api/types/errors';
import { TaskFailed } from '@/modules/core/tasks/task-result';
import TransactionFormDialog from '@/modules/history/events/tx/TransactionFormDialog.vue';
import '@test/i18n';

const { addTransactionHash } = vi.hoisted(() => ({
  addTransactionHash: vi.fn<ReturnType<typeof useHistoryTransactions>['addTransactionHash']>(),
}));

vi.mock('@/modules/history/events/tx/use-history-transactions', () => ({
  useHistoryTransactions: (): Pick<ReturnType<typeof useHistoryTransactions>, 'addTransactionHash'> => ({ addTransactionHash }),
}));

const payload = { associatedAddress: '0x123', blockchain: 'base', txRef: '0xabc' };

function renderDialog(): VueWrapper {
  return mount(TransactionFormDialog, {
    global: {
      plugins: [createPinia()],
      stubs: {
        BigDialog: {
          emits: ['confirm', 'cancel'],
          props: ['action', 'loading'],
          template: '<div><slot /><button :disabled="loading" @click="$emit(\'confirm\')">{{ action.primary }}</button></div>',
        },
        RuiAlert: { template: '<div><slot /></div>' },
        TransactionForm: {
          methods: { validate: () => true },
          props: ['errorMessages'],
          template: '<div>{{ errorMessages.txRef?.[0] }}</div>',
        },
      },
    },
    props: { modelValue: payload },
  });
}

describe('history/events/tx/TransactionFormDialog.vue', () => {
  beforeEach(() => {
    addTransactionHash.mockReset();
  });

  it('should retain a saved transaction for immediate retry and refresh only after decoding', async () => {
    addTransactionHash.mockResolvedValueOnce(ok('pending')).mockResolvedValueOnce(ok('decoded'));
    const wrapper = renderDialog();
    await wrapper.get('button').trigger('click');
    await flushPromises();

    expect(wrapper.text()).toContain('transactions.dialog.pending');
    expect(wrapper.get('button').text()).toBe('transactions.dialog.retry');
    expect(wrapper.emitted('reload')).toBeUndefined();
    expect(wrapper.emitted('update:modelValue')).toBeUndefined();

    await wrapper.get('button').trigger('click');
    await flushPromises();
    expect(addTransactionHash).toHaveBeenNthCalledWith(2, payload);
    expect(wrapper.emitted('reload')).toEqual([[{ location: 'base', txRef: '0xabc' }]]);
    expect(wrapper.emitted('update:modelValue')).toEqual([[undefined]]);
  });

  it('should offer to view a decoded transaction without importing again', async () => {
    addTransactionHash.mockResolvedValueOnce(ok('already_decoded'));
    const wrapper = renderDialog();
    await wrapper.get('button').trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('transactions.dialog.already_decoded');
    expect(wrapper.get('button').text()).toBe('transactions.dialog.view');
    await wrapper.get('button').trigger('click');
    await flushPromises();
    expect(addTransactionHash).toHaveBeenCalledOnce();
    expect(wrapper.emitted('update:modelValue')).toEqual([[undefined]]);
  });

  it('should show a task failure inline and keep the form open', async () => {
    addTransactionHash.mockResolvedValueOnce(err(TaskFailed({ message: 'RPC unavailable' })));
    const wrapper = renderDialog();
    await wrapper.get('button').trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('RPC unavailable');
    expect(wrapper.emitted('reload')).toBeUndefined();
  });

  it('should keep validation errors on the affected field', async () => {
    const cause = new ApiValidationError(JSON.stringify({ tx_ref: ['Invalid hash'] }));
    addTransactionHash.mockResolvedValueOnce(err(TaskFailed({ cause, message: 'Bad request' })));
    const wrapper = renderDialog();
    await wrapper.get('button').trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('Invalid hash');
  });
});
