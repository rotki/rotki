import type { useHistoryEventsApi } from '@/modules/history/api/events/use-history-events-api';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { RepullingTransactionResponse } from '@/modules/history/events/event-payloads';
import { createMock } from '@test/utils/create-mock';
import { flushPromises, mount } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok, type Result } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { beginSession, endSession } from '@/modules/core/session/session-lifecycle';
import { type TaskError, TaskFailed } from '@/modules/core/tasks/task-result';
import { HistoricalBalanceDivergenceResponse } from '@/modules/history/balances/types';
import { dataIssueDivergenceKey, useDataIssueDivergenceStore } from '@/modules/history/data-issues/use-data-issue-divergence-store';
import { useHistoryTransactionDecoding } from '@/modules/history/events/tx/use-history-transaction-decoding';
import DataIssueDivergenceRepull from './DataIssueDivergenceRepull.vue';

const { decode, decodeTransactions, hasPendingTransactions, refetch, repull } = vi.hoisted(() => ({
  decode: vi.fn<() => Promise<Result<boolean, TaskError>>>(),
  decodeTransactions: vi.fn<ReturnType<typeof useHistoryEventsApi>['decodeTransactions']>(),
  hasPendingTransactions: vi.fn<ReturnType<typeof useHistoryEventsApi>['hasPendingTransactions']>(),
  refetch: vi.fn<ReturnType<typeof useHistoryEventsApi>['repullingTransactions']>(),
  repull: vi.fn<() => Promise<RepullingTransactionResponse | undefined>>(),
}));

vi.mock('@/modules/history/events/tx/use-refresh-transactions', () => ({
  useRefreshTransactions: (): object => ({ refreshTransactions: vi.fn() }),
}));

vi.mock('@/modules/history/api/events/use-history-events-api', () => ({
  useHistoryEventsApi: (): object => ({ decodeTransactions, hasPendingTransactions, repullingTransactions: refetch }),
}));

vi.mock('@/modules/core/tasks/use-task-handler', () => ({
  useTaskHandler: (): object => ({
    async runTask(task: () => Promise<{ taskId: number }>): Promise<Result<boolean | RepullingTransactionResponse, TaskError>> {
      if ((await task()).taskId === 1)
        return decode();
      const result = await repull();
      return result ? ok(result) : err(TaskFailed({ message: 'refetch failed' }));
    },
  }),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): object => ({ getChainName: (chain: string): string => chain }),
}));

const address = '0x0000000000000000000000000000000000000001';
const empty = { newHistoryEventsCount: 0, newTransactions: {}, newTransactionsCount: 0 };
const submit = '[data-testid="divergence-repull"]';
const adjust = '[data-testid="divergence-adjust-range"]';

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((resolveFn) => {
    resolve = resolveFn;
  });
  return { promise, resolve };
}

function mountRepull(start?: number, busy = false, saved = false): ReturnType<typeof mount> {
  const chain = start === undefined ? 'arbitrum_one' : 'optimism';
  const issue = createMock<DataIssue>({ autoRemediationAttempts: [], asset: 'ETH', id: 7, kind: 'negative_balance', location: chain, locationLabel: address, tsEnd: 1800000000000 });
  const event = { blockNumber: 42, difference: '1', eventIdentifier: 1, groupIdentifier: null, onchainBalance: '1', timestamp: 1700000000, trackedBalance: '0', txHash: null };
  const divergence = HistoricalBalanceDivergenceResponse.parse({
    address,
    asset: 'ETH',
    firstDiverged: event,
    lastMatching: start === undefined ? null : { ...event, timestamp: start },
    location: chain,
    probes: [],
    status: start === undefined ? 'diverged_from_start' : 'diverged',
    tolerance: '0',
    totalEvents: 2,
  });
  if (saved)
    issue.autoRemediationAttempts.push({ divergence, strategy: 'balance_divergence', timestamp: 1800000001 });
  else
    useDataIssueDivergenceStore().setResult(dataIssueDivergenceKey(issue), divergence);
  return mount(DataIssueDivergenceRepull, {
    global: {
      stubs: {
        RuiDateTimePicker: {
          emits: ['update:modelValue'],
          props: ['label', 'minDate', 'maxDate', 'errorMessages'],
          template: `<div>
            <input type="number" :data-testid="label === 'generate.labels.start_date' ? 'repull-start' : 'repull-end'"
              :min="minDate instanceof Date ? minDate.getTime() / 1000 : (minDate ?? 0)" :max="maxDate"
              @change="$event.target.checkValidity() && $emit('update:modelValue', $event.target.value ? Number($event.target.value) : undefined)">
            {{ errorMessages.join(' ') }}
          </div>`,
        },
        RuiAlert: { props: ['description'], template: '<div>{{ description }}</div>' },
        RuiButton: { props: ['disabled', 'loading'], template: '<button :disabled="disabled"><slot /></button>' },
      },
    },
    props: { busy, chain, chainName: chain, issue },
  });
}

describe('divergence transaction re-pull', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.resetAllMocks();
    repull.mockResolvedValue(empty);
    refetch.mockResolvedValue({ taskId: 2 });
    hasPendingTransactions.mockResolvedValue(false);
    decodeTransactions.mockResolvedValue({ taskId: 1 });
    decode.mockResolvedValue(ok(true));
  });

  it('should offer the saved automatic window without a manual search', async () => {
    const wrapper = mountRepull(1699999954, false, true);
    await wrapper.get(submit).trigger('click');
    await flushPromises();
    expect(refetch).toHaveBeenCalledWith({ address, chain: 'optimism', fromTimestamp: 1699999954, toTimestamp: 1700000000 });
  });

  it.each([
    [undefined, 'arbitrum_one', 0],
    [1699999954, 'optimism', 1699999954],
    [1700000000, 'optimism', 1699999999],
  ] as const)('should use the account and inclusive interval starting at %s', async (start, chain, fromTimestamp) => {
    const wrapper = mountRepull(start);
    await wrapper.get(submit).trigger('click');
    await flushPromises();
    expect(refetch).toHaveBeenCalledWith({ address, chain, fromTimestamp, toTimestamp: 1700000000 });
    expect(decode).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain('data_issues.detail.divergence_repull.empty');
  });

  it('should apply an edited start and restore the suggested window on reset', async () => {
    const wrapper = mountRepull(1699999954);
    await wrapper.get(adjust).trigger('click');
    await wrapper.get('[data-testid="repull-start"]').setValue('1699900000');
    await wrapper.get(submit).trigger('click');
    await flushPromises();
    expect(refetch).toHaveBeenLastCalledWith({ address, chain: 'optimism', fromTimestamp: 1699900000, toTimestamp: 1700000000 });
    await wrapper.get(adjust).trigger('click');
    await wrapper.get(submit).trigger('click');
    expect(refetch).toHaveBeenLastCalledWith({ address, chain: 'optimism', fromTimestamp: 1699999954, toTimestamp: 1700000000 });
  });

  it.each([
    ['start', '1700000001', 'generate.validation.end_after_start'],
    ['start', '1700000000', 'generate.validation.end_after_start'],
    ['end', '1699999953', 'generate.validation.end_after_start'],
    ['end', '4102444800', 'rui.date_time_picker.date_in_future'],
    ['start', '-1', 'transactions.repulling.validation.before_epoch'],
    ['start', '', 'transactions.repulling.validation.date_non_empty'],
  ])('should block an invalid %s date "%s" until corrected', async (field, value, message) => {
    const wrapper = mountRepull(1699999954);
    await wrapper.get(adjust).trigger('click');
    const input = wrapper.get(`[data-testid="repull-${field}"]`);
    await input.setValue(value);
    expect(wrapper.text()).toContain(message);
    expect(wrapper.get(submit).attributes('disabled')).toBeDefined();
    await wrapper.get(submit).trigger('click');
    expect(refetch).not.toHaveBeenCalled();
    await input.setValue(field === 'start' ? '1699999900' : '1700000100');
    expect(wrapper.get(submit).attributes('disabled')).toBeUndefined();
    expect(wrapper.text()).not.toContain(message);
  });

  it('should keep the comparison when the local status check fails', async () => {
    repull.mockResolvedValue({ ...empty, needsDecoding: true });
    hasPendingTransactions.mockRejectedValueOnce(new Error('status unavailable'));
    const wrapper = mountRepull(1699999954);
    await wrapper.get(submit).trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('actions.repulling_transaction.unverified');
    expect(useDataIssueDivergenceStore().results.size).toBe(1);
  });

  it('should keep the comparison and allow a retry when a receipt is still missing', async () => {
    repull.mockResolvedValue({ ...empty, needsDecoding: true });
    hasPendingTransactions.mockResolvedValueOnce(true);
    const wrapper = mountRepull(1699999954);
    await wrapper.get(submit).trigger('click');
    await flushPromises();
    expect(decodeTransactions).toHaveBeenCalledExactlyOnceWith('optimism', false);
    expect(hasPendingTransactions).toHaveBeenCalledExactlyOnceWith({ address, chain: 'optimism', fromTimestamp: 1699999954, toTimestamp: 1700000000 });
    expect(wrapper.text()).toContain('actions.repulling_transaction.pending');
    expect(useDataIssueDivergenceStore().results.size).toBe(1);
    await wrapper.get(submit).trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('data_issues.detail.divergence_repull.updated');
  });

  it('should process pending transactions on the selected chain and invalidate the old comparison', async () => {
    repull.mockResolvedValue({ ...empty, newTransactions: { optimism: ['0x123'] }, newTransactionsCount: 1 });
    const wrapper = mountRepull(1699999954);
    await wrapper.get(submit).trigger('click');
    await flushPromises();
    expect(decodeTransactions).toHaveBeenCalledExactlyOnceWith('optimism', false);
    expect(wrapper.find(submit).exists()).toBe(false);
    expect(wrapper.text()).toContain('data_issues.detail.divergence_repull.updated');
  });

  it('should retry decoding pending transactions even when the retry inserts no hashes', async () => {
    repull.mockResolvedValueOnce({ ...empty, newTransactionsCount: 1 })
      .mockResolvedValueOnce({ ...empty, needsDecoding: true });
    decode.mockResolvedValueOnce(err(TaskFailed({ message: 'interrupted' })));
    const wrapper = mountRepull(1699999954);
    await wrapper.get(submit).trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('data_issues.detail.divergence_repull.failed');
    await wrapper.get(submit).trigger('click');
    await flushPromises();
    expect(decode).toHaveBeenCalledTimes(2);
    expect(wrapper.text()).toContain('data_issues.detail.divergence_repull.updated');
    expect(wrapper.find(submit).exists()).toBe(false);
  });

  it.each([
    { newTransactionsCount: 1 },
    { needsDecoding: true, newTransactionsCount: 0 },
  ])('should wait for a fresh decode before clearing the comparison with %o', async (changes) => {
    const previous = deferred<Result<boolean, TaskError>>();
    const fresh = deferred<Result<boolean, TaskError>>();
    decode.mockReturnValueOnce(previous.promise).mockReturnValueOnce(fresh.promise);
    repull.mockResolvedValue({ ...empty, ...changes });
    const wrapper = mountRepull(1699999954);
    const pending = useHistoryTransactionDecoding().decodeTransactionsTask('optimism');
    await flushPromises();
    expect(decode).toHaveBeenCalledOnce();

    await wrapper.get(submit).trigger('click');
    await flushPromises();
    expect(decode).toHaveBeenCalledOnce();
    previous.resolve(ok(true));
    await pending;
    await flushPromises();
    expect(decode).toHaveBeenCalledTimes(2);
    expect(wrapper.get(submit).attributes('disabled')).toBeDefined();
    expect(useDataIssueDivergenceStore().results.size).toBe(1);

    fresh.resolve(ok(true));
    await flushPromises();
    expect(useDataIssueDivergenceStore().results.size).toBe(0);
    expect(wrapper.text()).toContain('data_issues.detail.divergence_repull.updated');
  });

  it('should discard a pending decode when the session changes', async () => {
    const previous = deferred<Result<boolean, TaskError>>();
    decode.mockReturnValueOnce(previous.promise);
    repull.mockResolvedValue({ ...empty, needsDecoding: true });
    const wrapper = mountRepull(1699999954);
    const pending = useHistoryTransactionDecoding().decodeTransactionsTask('optimism');
    await wrapper.get(submit).trigger('click');
    await flushPromises();
    endSession();
    beginSession();
    previous.resolve(ok(true));
    await pending;
    await flushPromises();
    expect(decode).toHaveBeenCalledOnce();
    expect(useDataIssueDivergenceStore().results.size).toBe(1);
  });

  it('should prevent overlapping submissions and keep a failed range available for retry', async () => {
    let finish!: () => void;
    repull.mockReturnValue(new Promise<undefined>((resolve) => {
      finish = (): void => resolve(undefined);
    }));
    const wrapper = mountRepull();
    await wrapper.get(submit).trigger('click');
    await flushPromises();
    expect(wrapper.get(submit).attributes('disabled')).toBeDefined();
    expect(wrapper.get(adjust).attributes('disabled')).toBeDefined();
    const refreshed = mountRepull(undefined, false, true);
    expect(refreshed.get(submit).attributes('disabled')).toBeDefined();
    finish();
    await flushPromises();
    expect(refreshed.get(submit).attributes('disabled')).toBeUndefined();
    expect(wrapper.text()).toContain('data_issues.detail.divergence_repull.failed');
    expect(wrapper.get(submit).attributes('disabled')).toBeUndefined();
  });

  it('should disable the re-pull during an issue action', () => {
    expect(mountRepull(undefined, true).get(submit).attributes('disabled')).toBeDefined();
  });
});
