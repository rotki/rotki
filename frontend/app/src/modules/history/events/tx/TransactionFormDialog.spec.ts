import { createMock } from '@test/utils/create-mock';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { get } from '@vueuse/shared';
import { createPinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useRoute } from 'vue-router';
import { TaskFailed } from '@/modules/core/tasks/task-result';
import TransactionFormDialog from '@/modules/history/events/tx/TransactionFormDialog.vue';
import { useHistoryTransactions } from '@/modules/history/events/tx/use-history-transactions';

vi.mock(import('@/modules/history/events/tx/use-history-transactions'), { spy: true });

type HistoryTransactions = ReturnType<typeof useHistoryTransactions>;
const addTransactionHash = vi.fn<HistoryTransactions['addTransactionHash']>();
const payload = { associatedAddress: '0x123', blockchain: 'base', txRef: '0xabc' };

function renderDialog(submit?: HistoryTransactions['addTransactionHash']): VueWrapper {
  if (submit)
    vi.mocked(useHistoryTransactions).mockReturnValueOnce(createMock<HistoryTransactions>({ addTransactionHash: submit }));

  return mount(TransactionFormDialog, {
    global: {
      plugins: [createPinia()],
      stubs: {
        BigDialog: {
          emits: ['confirm', 'cancel'],
          props: ['action', 'failure', 'failureTitle', 'loading'],
          template: '<div><span v-if="failure">{{ failureTitle }} {{ failure }}</span><slot /><button :disabled="loading" @click="$emit(\'confirm\')">{{ action.primary }}</button></div>',
        },
        RuiAlert: { template: '<div><slot /></div>' },
        TransactionForm: {
          methods: { validate: () => true },
          props: ['errorMessages'],
          template: '<div data-testid="tx-account-error">{{ errorMessages.associatedAddress?.[0] }}</div>',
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

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('should retain a saved transaction for immediate retry and refresh only after decoding', async () => {
    addTransactionHash.mockResolvedValueOnce(ok('pending')).mockResolvedValueOnce(ok('decoded'));
    const wrapper = renderDialog(addTransactionHash);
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
    const wrapper = renderDialog(addTransactionHash);
    await wrapper.get('button').trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('transactions.dialog.already_decoded');
    expect(wrapper.get('button').text()).toBe('transactions.dialog.view');
    await wrapper.get('button').trigger('click');
    await flushPromises();
    expect(get(useRoute()).query.txRefs).toEqual([payload.txRef]);
    expect(addTransactionHash).toHaveBeenCalledOnce();
    expect(wrapper.emitted('update:modelValue')).toEqual([[undefined]]);
  });

  it('should show a task failure inline and keep the form open', async () => {
    addTransactionHash.mockResolvedValueOnce(err(TaskFailed({ message: 'RPC unavailable' })));
    const wrapper = renderDialog(addTransactionHash);
    await wrapper.get('button').trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('transactions.dialog.add_tx_error RPC unavailable');
    expect(wrapper.emitted('reload')).toBeUndefined();
    expect(wrapper.emitted('update:modelValue')).toBeUndefined();

    addTransactionHash.mockResolvedValueOnce(ok(true));
    await wrapper.get('button').trigger('click');
    await flushPromises();
    expect(wrapper.text()).not.toContain('RPC unavailable');
    expect(wrapper.emitted('reload')).toEqual([[{ location: 'base', txRef: '0xabc' }]]);
    expect(wrapper.emitted('update:modelValue')).toEqual([[undefined]]);
  });

  it('should show a 400 from the import request on the associated address field', async () => {
    const request = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(Response.json({
      message: JSON.stringify({ associated_address: ['Address is not tracked'] }),
      result: null,
    }, { status: 400 }));
    const wrapper = renderDialog();
    await wrapper.get('button').trigger('click');
    await vi.waitFor(() => {
      expect(wrapper.get('[data-testid="tx-account-error"]').text()).toBe('Address is not tracked');
    });
    expect(request).toHaveBeenCalledWith(
      `${process.env.VITE_BACKEND_URL}/api/1/blockchains/transactions`,
      expect.objectContaining({ method: 'PUT' }),
    );
    expect(wrapper.text()).not.toContain('transactions.dialog.add_tx_error');
    expect(wrapper.emitted('reload')).toBeUndefined();
  });
});
