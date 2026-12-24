import type { useAddressNameResolution } from '@/modules/accounts/address-book/use-address-name-resolution';
import type { DetectionResult, UseDataIssuesDetectionReturn } from '@/modules/history/data-issues/use-data-issues-detection';
import type { useHistoryTransactionDecoding } from '@/modules/history/events/tx/use-history-transaction-decoding';
import type { AccountReport, UseBucketReconciliationApiReturn } from '@/modules/history/reconciliation/api/use-bucket-reconciliation-api';
import type { InspectedBucket, ReconciliationAccount, ReconciliationResponse, StatusCounts } from '@/modules/history/reconciliation/schemas';
import type { NamedFailure } from '@/modules/shell/components/named-failure';
import { bigNumberify } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { FetchError } from 'ofetch';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useRouter } from 'vue-router';
import { RequestCancelledError } from '@/modules/core/api/request-queue/errors';
import { createStatusError } from '@/modules/core/api/response-handlers';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import { beginSession } from '@/modules/core/session/session-lifecycle';
import { TaskFailed } from '@/modules/core/tasks/task-result';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useDataIssuesAutoReload } from '@/modules/history/data-issues/use-data-issues-auto-reload';
import ReconciliationView from '@/modules/history/reconciliation/ReconciliationView.vue';
import { useBucketReconciliationStore } from '@/modules/history/reconciliation/use-bucket-reconciliation-store';
import { reconciliationAccountKey } from '@/modules/history/reconciliation/use-reconciliation-rows';
import { createRuiPlugin } from '@/plugins/rui';

const recovery = vi.hoisted(() => ({
  accounts: vi.fn<(chains: string[]) => { address: string; chain: string }[]>(() => []),
  decode: vi.fn<ReturnType<typeof useHistoryTransactionDecoding>['decodeTransactionsTask']>(async () => ok(undefined)),
  process: vi.fn<() => Promise<boolean>>(async () => true),
  refresh: vi.fn<() => Promise<void>>(),
  sync: vi.fn<() => Promise<void>>(),
}));

vi.mock('@/modules/history/events/tx/use-history-transaction-accounts', () => ({
  useHistoryTransactionAccounts: (): { getAllAccounts: typeof recovery.accounts } => ({ getAllAccounts: recovery.accounts }),
}));

vi.mock('@/modules/history/events/tx/use-refresh-transactions', () => ({
  useRefreshTransactions: (): { refreshTransactions: typeof recovery.sync } => ({ refreshTransactions: recovery.sync }),
}));

vi.mock('@/modules/history/events/tx/use-history-transaction-decoding', () => ({
  useHistoryTransactionDecoding: (): { decodeTransactionsTask: typeof recovery.decode } => ({ decodeTransactionsTask: recovery.decode }),
}));

vi.mock('@/modules/balances/use-blockchain-balances', () => ({
  useBlockchainBalances: (): { refreshBlockchainBalances: typeof recovery.refresh } => ({ refreshBlockchainBalances: recovery.refresh }),
}));

vi.mock('@/modules/history/balances/use-historical-balances', () => ({
  useHistoricalBalances: (): { triggerHistoricalBalancesProcessing: typeof recovery.process } => ({ triggerHistoricalBalancesProcessing: recovery.process }),
}));

const { detectMock, fetchAccount, fetchSummary } = vi.hoisted(() => ({
  detectMock: vi.fn<() => Promise<DetectionResult>>(async () => ({ cancelled: false, compared: 0, conflict: false, success: true })),
  fetchAccount: vi.fn<UseBucketReconciliationApiReturn['fetchAccount']>(),
  fetchSummary: vi.fn<(asset?: string) => Promise<ReconciliationResponse>>(),
}));

vi.mock('@/modules/accounts/address-book/use-address-name-resolution', () => ({
  useAddressNameResolution: (): ReturnType<typeof useAddressNameResolution> =>
    createMock<ReturnType<typeof useAddressNameResolution>>({
      getAddressName: () => undefined,
    }),
}));

vi.mock('@/modules/history/reconciliation/api/use-bucket-reconciliation-api', () => ({
  ACCOUNT_PAGE_SIZE: 50,
  MAX_ACCOUNT_BUCKETS: 500,
  useBucketReconciliationApi: (): UseBucketReconciliationApiReturn => ({ fetchAccount, fetchSummary }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-auto-reload', () => ({
  useDataIssuesAutoReload: vi.fn(),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-detection', async () => {
  const { ref } = await import('vue');
  return {
    useDataIssuesDetection: (reload: () => Promise<void>): UseDataIssuesDetectionReturn => ({
      detect: async (): Promise<DetectionResult> => {
        const result = await detectMock();
        if (result.success)
          await reload();
        return result;
      },
      detectFailure: ref<NamedFailure | undefined>(undefined),
      detecting: ref<boolean>(false),
    }),
  };
});

function accountReport(account?: ReconciliationAccount): AccountReport {
  return { account, processing: false, stale: false };
}

function counts(overrides: Partial<StatusCounts> = {}): StatusCounts {
  return { blocked: 0, mismatch: 0, notCompared: 0, pending: 0, reconciled: 0, ...overrides };
}

function account(overrides: Partial<ReconciliationAccount> = {}): ReconciliationAccount {
  return {
    counts: counts({ reconciled: 1 }),
    historySyncedTo: 100,
    isExchange: false,
    lastComparedAt: 100,
    lastEventTs: 1000,
    location: 'ethereum',
    locationLabel: '0x0000000000000000000000000000000000000001',
    ...overrides,
  };
}

function report(stale = false, overrides: Partial<ReconciliationResponse> = {}): ReconciliationResponse {
  const totals = counts(stale ? { pending: 1 } : { reconciled: 1 });
  return {
    accounts: [account({ counts: totals })],
    bucketsTotal: 1,
    processing: false,
    stale,
    totals,
    ...overrides,
  };
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

function mountView(options: { rui?: boolean; seed?: ReconciliationResponse; stubTable?: boolean } = {}): VueWrapper {
  const pinia = createPinia();
  setActivePinia(pinia);
  if (options.seed)
    useBucketReconciliationStore().setSummary(options.seed);
  return mount(ReconciliationView, {
    global: {
      plugins: options.rui === false ? [pinia] : [pinia, createRuiPlugin({})],
      stubs: {
        BucketTraceDrawer: true,
        DataIssuesTabs: true,
        ...(options.stubTable === false ? {} : { ReconciliationTable: true }),
        TablePageLayout: { template: '<main><slot /></main>' },
      },
    },
  });
}

describe('reconciliationView', () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    fetchAccount.mockReset().mockResolvedValue(accountReport());
    await useRouter().replace({ query: {} });
  });

  it('should stop offering a check when returning to a cached view after history becomes stale', async () => {
    fetchSummary.mockResolvedValue(report(true));
    const wrapper = mountView({ rui: false, seed: report(false) });
    await flushPromises();

    expect(wrapper.get('[data-testid="reconciliation-check-now"]').attributes('disabled')).toBeDefined();
    expect(wrapper.find('[data-testid="reconciliation-recalculating"]').exists()).toBe(true);
  });

  it.each(['attention', 'all'])('should display a blocked exchange account in the %s view', async (view) => {
    await useRouter().replace({ query: { view } });
    const blocked = counts({ blocked: 1 });
    const summary = report(false, {
      accounts: [account({ counts: blocked, isExchange: true, lastComparedAt: null, location: 'kraken', locationLabel: 'Kraken 1' })],
      totals: blocked,
    });
    fetchSummary.mockResolvedValue(summary);

    const wrapper = mountView({ seed: summary, stubTable: false });
    await flushPromises();

    expect(wrapper.get('[data-testid="reconciliation-table"]').text()).toContain('Kraken 1');
    expect(wrapper.find('[data-testid="reconciliation-nothing-attention"]').exists()).toBe(false);
  });

  it('should explain that the report is unavailable on 404 instead of offering a retry or check', async () => {
    fetchSummary.mockRejectedValue(createStatusError(404, 'Historical balance reconciliation is disabled', {
      cause: 'not_found',
      message: 'Historical balance reconciliation is disabled',
      result: null,
    }));

    const wrapper = mountView({ rui: false });
    await flushPromises();

    expect(wrapper.find('[data-testid="reconciliation-unavailable"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="reconciliation-summary-error"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="reconciliation-check-now"]').exists()).toBe(false);
  });

  it('should name the backend reason without retry for an internal error', async () => {
    fetchSummary.mockRejectedValue(createStatusError(500, 'database is locked', {
      cause: 'internal',
      message: 'database is locked',
      result: null,
    }));

    const wrapper = mountView({ rui: false });
    await flushPromises();

    const strip = wrapper.get('[data-testid="reconciliation-summary-error"]');
    expect(strip.text()).toContain('data_issues.reconciliation.failure.load');
    expect(strip.text()).toContain('database is locked');
    expect(strip.find('[data-testid="failure-strip-retry"]').exists()).toBe(false);
  });

  it('should say the backend is unreachable and recover on retry', async () => {
    fetchSummary
      .mockRejectedValueOnce(new FetchError('[GET] "http://127.0.0.1/api": <no response>'))
      .mockResolvedValue(report(false));

    const wrapper = mountView({ rui: false });
    await flushPromises();

    const strip = wrapper.get('[data-testid="reconciliation-summary-error"]');
    expect(strip.text()).toContain('common.backend_unreachable');
    await strip.get('[data-testid="failure-strip-retry"]').trigger('click');
    await flushPromises();

    expect(fetchSummary).toHaveBeenCalledTimes(2);
    expect(wrapper.find('[data-testid="reconciliation-summary-error"]').exists()).toBe(false);
  });

  it('should stay on needs attention when a refresh clears the last mismatch', async () => {
    const mismatch = counts({ mismatch: 1 });
    fetchSummary
      .mockResolvedValueOnce(report(false, { accounts: [account({ counts: mismatch })], totals: mismatch }))
      .mockResolvedValue(report(false));

    const wrapper = mountView();
    await flushPromises();
    expect(wrapper.find('[data-testid="reconciliation-nothing-attention"]').exists()).toBe(false);

    const [[reload]] = vi.mocked(useDataIssuesAutoReload).mock.calls;
    await reload();
    await flushPromises();

    expect(wrapper.find('[data-testid="reconciliation-nothing-attention"]').exists()).toBe(true);
  });

  it('should fetch an asset-filtered summary on deep link without overwriting global badge totals', async () => {
    const assetId = 'eip155:1/erc20:0x6df1C1E379bC5a00a7b4C6e67A203333772f45A8';
    const globalTotals = counts({ blocked: 2, mismatch: 1, pending: 10, reconciled: 5 });
    const filteredTotals = counts({ pending: 1 });
    const acc1 = account({ counts: globalTotals, locationLabel: '0x1111' });
    const acc2 = account({ counts: filteredTotals, locationLabel: '0x2222' });
    const globalReport = report(false, { accounts: [acc1, acc2], bucketsTotal: 18, totals: globalTotals });
    const filteredReport = report(false, { accounts: [acc2], bucketsTotal: 1, totals: filteredTotals });
    fetchSummary.mockImplementation(async (asset?: string) => (asset === assetId ? filteredReport : globalReport));

    await useRouter().replace({ query: { asset: assetId, view: 'all' } });
    const wrapper = mountView();
    await flushPromises();

    expect(useBucketReconciliationStore().attention).toBe(3);
    const table = wrapper.getComponent({ name: 'ReconciliationTable' });
    expect(table.props('autoExpand')).toBe(true);
    expect(table.props('accounts')).toEqual([acc2]);

    await wrapper.get('[data-testid="reconciliation-clear-filters"]').trigger('click');
    await flushPromises();
    expect(useRouter().currentRoute.value.query.asset).toBeUndefined();
    expect(table.props('autoExpand')).toBe(false);
    expect(table.props('accounts')).toHaveLength(2);
  });

  it('should ignore stale asset filter responses that resolve late', async () => {
    const acc = account({ locationLabel: '0x1111' });
    const base = report(false, { accounts: [acc] });
    const slow = deferred<ReconciliationResponse>();
    fetchSummary.mockImplementation(async (asset?: string) => (asset === 'ET' ? slow.promise : base));
    fetchAccount.mockResolvedValue(accountReport({ ...acc, buckets: [], pagination: { limit: 50, offset: 0, total: 0 } }));

    const wrapper = mountView();
    await flushPromises();
    wrapper.getComponent({ name: 'ReconciliationTable' }).vm.$emit('expand', acc);
    await flushPromises();
    fetchAccount.mockClear();

    await useRouter().replace({ query: { asset: 'ET', view: 'all' } });
    await useRouter().replace({ query: { asset: 'ETH', view: 'all' } });
    await flushPromises();
    expect(fetchAccount).toHaveBeenCalledTimes(1);
    expect(fetchAccount).toHaveBeenLastCalledWith(expect.objectContaining({ asset: 'ETH' }));

    slow.resolve(base);
    await flushPromises();
    expect(fetchAccount).toHaveBeenCalledTimes(1);
  });

  it('should isolate filtered summary failures from global summaryFailure and recover on retry', async () => {
    const globalReport = report(false);
    let failFilter = true;
    fetchSummary.mockImplementation(async (asset?: string) => {
      if (asset && failFilter)
        throw new FetchError('[GET] "http://127.0.0.1/api": <no response>');
      return globalReport;
    });

    await useRouter().replace({ query: { asset: 'USDC', view: 'all' } });
    const wrapper = mountView();
    await flushPromises();

    expect(useBucketReconciliationStore().summaryFailed).toBe(false);
    expect(wrapper.find('[data-testid="reconciliation-empty-filtered"]').exists()).toBe(false);
    const strip = wrapper.get('[data-testid="reconciliation-filter-error"]');

    failFilter = false;
    await strip.get('[data-testid="failure-strip-retry"]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid="reconciliation-filter-error"]').exists()).toBe(false);
    expect(wrapper.getComponent({ name: 'ReconciliationTable' }).props('accounts')).toEqual(globalReport.accounts);
  });

  it('should filter accounts by human-readable chain name and show empty-filtered notice', async () => {
    const arb = account({ location: 'arbitrum_one', locationLabel: '0x1111' });
    const eth = account({ location: 'ethereum', locationLabel: '0x2222' });
    fetchSummary.mockResolvedValue(report(false, { accounts: [arb, eth] }));

    await useRouter().replace({ query: { account: 'arbitrum one', view: 'all' } });
    const wrapper = mountView();
    await flushPromises();

    const table = wrapper.getComponent({ name: 'ReconciliationTable' });
    expect(table.props('accounts')).toEqual([arb]);

    await useRouter().replace({ query: { account: 'no-such-account', view: 'all' } });
    await flushPromises();
    expect(table.props('accounts')).toEqual([]);
    expect(wrapper.find('[data-testid="reconciliation-empty-filtered"]').exists()).toBe(true);
  });

  it('should keep the table visible for deep links even when nothing has been compared yet', async () => {
    const pending = counts({ pending: 2 });
    fetchSummary.mockResolvedValue(report(false, {
      accounts: [account({ counts: pending, lastComparedAt: null })],
      bucketsTotal: 2,
      totals: pending,
    }));

    await useRouter().replace({ query: { asset: 'ETH', view: 'all' } });
    const wrapper = mountView();
    await flushPromises();

    expect(wrapper.find('[data-testid="reconciliation-never-checked"]').exists()).toBe(false);
    expect(wrapper.findComponent({ name: 'ReconciliationTable' }).exists()).toBe(true);
  });

  async function openTrace(): Promise<VueWrapper> {
    const totals = counts({ mismatch: 1 });
    const owner = account({ counts: totals });
    const target: InspectedBucket = {
      account: owner,
      bucket: {
        asset: 'ETH',
        check: null,
        derivedBalance: bigNumberify('0.00123'),
        issueId: null,
        issueKind: null,
        lastEventTs: null,
        observedAt: null,
        observedBalance: bigNumberify(0),
        protocol: null,
        reasons: [],
        status: 'mismatch',
        stop: null,
      },
    };
    fetchSummary.mockResolvedValue(report(false, { accounts: [owner], totals }));
    fetchAccount.mockResolvedValue(accountReport({ ...owner, buckets: [target.bucket] }));
    const wrapper = mountView();
    await flushPromises();
    const table = wrapper.getComponent({ name: 'ReconciliationTable' });
    table.vm.$emit('expand', owner);
    await flushPromises();
    table.vm.$emit('inspect-trace', target);
    await flushPromises();
    return wrapper;
  }

  it('should refresh an open trace even when the next comparison has identical amounts', async () => {
    const wrapper = await openTrace();
    const drawer = wrapper.getComponent({ name: 'BucketTraceDrawer' });
    expect(drawer.props('modelValue')).toBe(true);
    const original: InspectedBucket = drawer.props('target');
    expect(original.bucket.derivedBalance?.toFixed()).toBe('0.00123');
    const [[reload]] = vi.mocked(useDataIssuesAutoReload).mock.calls;
    const pending = deferred<AccountReport>();
    fetchAccount.mockReturnValueOnce(pending.promise);
    const refresh = reload();
    await flushPromises();
    expect(drawer.props('refreshing')).toBe(true);
    const updated = { ...original.bucket, derivedBalance: bigNumberify('2.45') };
    pending.resolve(accountReport({ ...original.account, buckets: [updated] }));
    await refresh;
    await flushPromises();
    const current: InspectedBucket = drawer.props('target');
    expect(current.bucket.derivedBalance?.toFixed()).toBe('2.45');
    expect(drawer.props('refreshing')).toBe(false);
    fetchAccount.mockResolvedValue(accountReport({ ...original.account, buckets: [{ ...updated }] }));
    await reload();
    await flushPromises();
    expect(drawer.props('target')).not.toBe(current);
    expect(fetchAccount).toHaveBeenCalledTimes(3);
  });

  it('should refresh a trace on later summaries after the account request fails and the fallback succeeds', async () => {
    const wrapper = await openTrace();
    const drawer = wrapper.getComponent({ name: 'BucketTraceDrawer' });
    const original: InspectedBucket = drawer.props('target');
    const [[reload]] = vi.mocked(useDataIssuesAutoReload).mock.calls;
    fetchAccount.mockRejectedValueOnce(new Error('Account refresh failed'));
    await reload();
    await flushPromises();
    expect(fetchAccount).toHaveBeenCalledTimes(3);
    expect(drawer.props('refreshFailure')).toBeUndefined();

    const totals = counts({ mismatch: 1 });
    fetchSummary.mockResolvedValue(report(false, { accounts: [account({ counts: totals, lastComparedAt: 200 })], totals }));
    const updated = { ...original.bucket, derivedBalance: bigNumberify('2.45') };
    fetchAccount.mockResolvedValue(accountReport({ ...original.account, buckets: [updated] }));
    await reload();
    await flushPromises();
    const current: InspectedBucket = drawer.props('target');
    expect(current.bucket.derivedBalance?.toFixed()).toBe('2.45');
  });

  it.each(['processing', 'stale'] as const)('should recheck a missing trace after a %s report', async (flag) => {
    const wrapper = await openTrace();
    const drawer = wrapper.getComponent({ name: 'BucketTraceDrawer' });
    const original: InspectedBucket = drawer.props('target');
    const [[reload]] = vi.mocked(useDataIssuesAutoReload).mock.calls;
    fetchSummary.mockResolvedValue(report());
    fetchAccount.mockResolvedValueOnce({ ...accountReport(), [flag]: true });
    await reload();
    await flushPromises();
    expect(drawer.props('modelValue')).toBe(true);
    expect(drawer.props('refreshing')).toBe(true);
    expect(wrapper.text()).not.toContain('data_issues.reconciliation.trace.removed');

    const updated = { ...original.bucket, status: 'reconciled' as const };
    fetchSummary.mockResolvedValue(report());
    fetchAccount.mockResolvedValue(accountReport(account({ buckets: [updated] })));
    await reload();
    await flushPromises();
    expect(drawer.props('refreshing')).toBe(false);
    const current: InspectedBucket = drawer.props('target');
    expect(current.bucket).toEqual(updated);
  });

  it('should restore the open trace after cancelling an account reload', async () => {
    const wrapper = await openTrace();
    const drawer = wrapper.getComponent({ name: 'BucketTraceDrawer' });
    const original: InspectedBucket = drawer.props('target');
    const [[reload]] = vi.mocked(useDataIssuesAutoReload).mock.calls;
    fetchAccount.mockRejectedValueOnce(new RequestCancelledError('aborted'));
    await reload();
    await flushPromises();
    expect(drawer.props('refreshing')).toBe(false);
    expect(drawer.props('modelValue')).toBe(true);
    expect(drawer.props('target')).toEqual(original);
    expect(drawer.props('refreshFailure')).toBeUndefined();
  });

  it('should keep a resolved trace across attention filtering and close only after confirming removal', async () => {
    const wrapper = await openTrace();
    const drawer = wrapper.getComponent({ name: 'BucketTraceDrawer' });
    const original: InspectedBucket = drawer.props('target');
    const [[reload]] = vi.mocked(useDataIssuesAutoReload).mock.calls;
    fetchSummary.mockResolvedValue(report());
    const resolved = { ...original.bucket, status: 'reconciled' as const };
    fetchAccount.mockResolvedValueOnce(accountReport(account({
      buckets: [{ ...resolved, protocol: 'aave' }],
      pagination: { limit: 1, offset: 0, total: 2 },
    }))).mockResolvedValueOnce(accountReport(account({ buckets: [resolved] })));
    await reload();
    await flushPromises();
    expect(fetchAccount).toHaveBeenLastCalledWith({
      asset: 'ETH',
      limit: 50,
      location: 'ethereum',
      locationLabel: original.account.locationLabel,
      offset: 1,
    });
    expect(drawer.props('modelValue')).toBe(true);
    expect(drawer.props('target')).toEqual({ account: account({ buckets: [resolved] }), bucket: resolved });

    fetchSummary.mockResolvedValue(report());
    fetchAccount.mockResolvedValue(accountReport());
    await reload();
    await flushPromises();
    expect(drawer.props('modelValue')).toBe(false);
    expect(wrapper.text()).toContain('data_issues.reconciliation.trace.removed');
  });

  it('should retry a failed lookup without treating a hidden balance as removed', async () => {
    const wrapper = await openTrace();
    const drawer = wrapper.getComponent({ name: 'BucketTraceDrawer' });
    const [[reload]] = vi.mocked(useDataIssuesAutoReload).mock.calls;
    fetchSummary.mockResolvedValue(report());
    fetchAccount.mockRejectedValueOnce(new Error('Account lookup failed'));
    await reload();
    await flushPromises();
    expect(drawer.props('modelValue')).toBe(true);
    expect(drawer.props('refreshFailure')).toEqual(new Error('Account lookup failed'));
    drawer.vm.$emit('retry');
    await flushPromises();
    expect(fetchAccount).toHaveBeenCalledTimes(3);
    expect(drawer.props('refreshFailure')).toBeUndefined();
    expect(drawer.props('modelValue')).toBe(true);
  });

  it('should ignore a late hidden balance lookup after closing and reopening a trace', async () => {
    const wrapper = await openTrace();
    const drawer = wrapper.getComponent({ name: 'BucketTraceDrawer' });
    const original: InspectedBucket = drawer.props('target');
    const [[reload]] = vi.mocked(useDataIssuesAutoReload).mock.calls;
    const pending = deferred<AccountReport>();
    fetchSummary.mockResolvedValue(report());
    fetchAccount.mockReturnValueOnce(pending.promise);
    await reload();
    await flushPromises();
    expect(drawer.props('refreshing')).toBe(true);
    drawer.vm.$emit('update:modelValue', false);
    await flushPromises();
    fetchSummary.mockResolvedValue(report());
    await reload();
    await flushPromises();
    expect(fetchAccount).toHaveBeenCalledTimes(2);
    wrapper.getComponent({ name: 'ReconciliationTable' }).vm.$emit('inspect-trace', original);
    await flushPromises();
    pending.resolve(accountReport());
    await flushPromises();
    expect(drawer.props('modelValue')).toBe(true);
    expect(drawer.props('target')).toEqual(original);
  });

  it('should reload open accounts only once when adding or clearing an asset filter flips the default view', async () => {
    const mismatch = counts({ mismatch: 1 });
    const acc = account({ counts: mismatch, locationLabel: '0x1111' });
    const globalReport = report(false, { accounts: [acc], totals: mismatch });
    const filtered = deferred<ReconciliationResponse>();
    fetchSummary.mockImplementation(async (asset?: string) => (asset ? filtered.promise : globalReport));
    fetchAccount.mockResolvedValue(accountReport({ ...acc, buckets: [], pagination: { limit: 50, offset: 0, total: 0 } }));

    const wrapper = mountView();
    await flushPromises();
    wrapper.getComponent({ name: 'ReconciliationTable' }).vm.$emit('expand', acc);
    await flushPromises();
    fetchAccount.mockClear();

    await useRouter().replace({ query: { asset: 'USDC' } });
    await flushPromises();
    expect(fetchAccount).not.toHaveBeenCalled();

    filtered.resolve(globalReport);
    await flushPromises();
    expect(fetchAccount).toHaveBeenCalledTimes(1);
    expect(fetchAccount).toHaveBeenLastCalledWith(expect.objectContaining({ asset: 'USDC', status: undefined }));

    fetchAccount.mockClear();
    await wrapper.get('[data-testid="reconciliation-clear-filters"]').trigger('click');
    await flushPromises();
    expect(fetchAccount).toHaveBeenCalledTimes(1);
    expect(fetchAccount).toHaveBeenLastCalledWith(expect.objectContaining({ asset: undefined, status: ['mismatch', 'blocked'] }));
  });

  it('should not show the nothing-needs-attention notice while an asset filter is loading or failed in attention view', async () => {
    const pending = deferred<ReconciliationResponse>();
    const globalReport = report(false);
    fetchSummary.mockImplementation(async (asset?: string) => (asset ? pending.promise : globalReport));

    await useRouter().replace({ query: { asset: 'USDC', view: 'attention' } });
    const wrapper = mountView();
    await flushPromises();

    expect(wrapper.find('[data-testid="reconciliation-nothing-attention"]').exists()).toBe(false);

    fetchSummary.mockImplementation(async (asset?: string) => {
      if (asset)
        throw new FetchError('[GET] "http://127.0.0.1/api": <no response>');
      return globalReport;
    });
    await useRouter().replace({ query: { asset: 'DAI', view: 'attention' } });
    await flushPromises();

    expect(wrapper.find('[data-testid="reconciliation-filter-error"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="reconciliation-nothing-attention"]').exists()).toBe(false);
  });

  it('should disable Check now and show processing while cost basis processingPhase is active', async () => {
    fetchSummary.mockResolvedValue(report(false, { processing: false }));
    const wrapper = mountView({ rui: true });
    await flushPromises();

    const header = wrapper.getComponent({ name: 'ReconciliationHeader' });
    expect(header.props('disabled')).toBe(false);
    expect(header.props('processing')).toBe(false);

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingProgressed(
      HistoricalBalanceProcessingPhase.COST_BASIS,
    );
    await flushPromises();

    expect(header.props('disabled')).toBe(true);
    expect(header.props('processing')).toBe(true);
  });

  it.each([
    ['history_pending_decoding', 'decode'],
    ['history_not_synced', 'sync'],
    ['observation_stale', 'refresh'],
    ['result_expired', 'refresh'],
    ['never_compared', 'process'],
  ] as const)('should show unchecked rows and offer recovery for %s', async (reason, action) => {
    beginSession();
    const totals = counts({ pending: 2 });
    fetchSummary.mockResolvedValue(report(false, {
      accounts: [account({ counts: totals, lastComparedAt: null })],
      checkBlocker: 'never_processed',
      pendingReasons: [reason],
      recovery: [{ chain: 'eth', decode: action === 'decode', detectAddresses: [], refresh: action === 'refresh' }],
      totals,
    }));
    const wrapper = mountView();
    await flushPromises();
    expect(wrapper.getComponent({ name: 'ReconciliationTable' }).props('autoExpand')).toBe(true);
    expect(wrapper.get('[data-testid="reconciliation-check-now"]').text()).toContain(`data_issues.reconciliation.check.${action}`);

    fetchSummary.mockResolvedValue(report(false, { checkBlocker: 'busy', processing: true }));
    await wrapper.get('[data-testid="reconciliation-check-now"]').trigger('click');
    await flushPromises();
    expect(recovery[action]).toHaveBeenCalledOnce();
    expect(detectMock).not.toHaveBeenCalled();

    const ready = report(false, { checkBlocker: null });
    fetchSummary.mockResolvedValue(ready);
    useBucketReconciliationStore().setSummary(ready);
    await flushPromises();
    expect(detectMock).toHaveBeenCalledOnce();
  });

  it('should decode the affected chain even when no receipts are available', async () => {
    beginSession();
    fetchSummary.mockResolvedValue(report(false, {
      pendingReasons: ['history_pending_decoding'],
      recovery: [{ chain: 'eth', decode: true, detectAddresses: [], refresh: false }],
    }));
    const wrapper = mountView();
    await flushPromises();
    await wrapper.get('[data-testid="reconciliation-check-now"]').trigger('click');
    await flushPromises();
    expect(recovery.decode).toHaveBeenCalledWith('eth');
  });

  it('should show a decode failure and still compare ready balances', async () => {
    beginSession();
    fetchSummary.mockResolvedValue(report(false, {
      recovery: [{ chain: 'eth', decode: true, detectAddresses: [], refresh: false }],
    }));
    recovery.decode.mockResolvedValueOnce(err(TaskFailed({ message: 'Receipt retrieval failed' })));
    const wrapper = mountView();
    await flushPromises();
    await wrapper.get('[data-testid="reconciliation-check-now"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="reconciliation-check-error"]').text()).toContain('Receipt retrieval failed');
    expect(detectMock).toHaveBeenCalledOnce();
  });

  it('should keep the recovery error visible if comparison also fails', async () => {
    beginSession();
    fetchSummary.mockResolvedValue(report(false, {
      recovery: [{ chain: 'eth', decode: true, detectAddresses: [], refresh: false }],
    }));
    recovery.decode.mockResolvedValueOnce(err(TaskFailed({ message: 'Missing receipt' })));
    detectMock.mockResolvedValueOnce({ cancelled: false, conflict: true, message: 'History busy', success: false });
    const wrapper = mountView();
    await flushPromises();
    await wrapper.get('[data-testid="reconciliation-check-now"]').trigger('click');
    await flushPromises();
    const error = wrapper.get('[data-testid="reconciliation-check-error"]').text();
    expect(error).toContain('History busy');
    expect(error).toContain('Missing receipt');
  });

  it('should rotate through outstanding actions when a receipt stays missing', async () => {
    beginSession();
    fetchSummary.mockResolvedValue(report(false, {
      pendingReasons: ['history_pending_decoding', 'history_not_synced'],
      recovery: [{ chain: 'eth', decode: true, detectAddresses: [], refresh: true }],
    }));
    const wrapper = mountView();
    await flushPromises();
    const button = wrapper.get('[data-testid="reconciliation-check-now"]');
    for (const action of ['decode', 'sync', 'refresh']) {
      expect(button.text()).toContain(`data_issues.reconciliation.check.${action}`);
      await button.trigger('click');
      await flushPromises();
    }
    expect(detectMock).toHaveBeenCalledTimes(3);
    expect(button.text()).toContain('data_issues.reconciliation.check.decode');
  });

  it('should compare ready balances after a history request throws', async () => {
    beginSession();
    fetchSummary.mockResolvedValue(report(false, { pendingReasons: ['history_not_synced'] }));
    recovery.sync.mockRejectedValueOnce(new Error('Sync failed'));
    const wrapper = mountView();
    await flushPromises();
    await wrapper.get('[data-testid="reconciliation-check-now"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="reconciliation-check-error"]').text()).toContain('Sync failed');
    expect(detectMock).toHaveBeenCalledOnce();
  });

  it('should detect missing tokens only on affected accounts and refresh expired observations independently', async () => {
    beginSession();
    fetchSummary.mockResolvedValue(report(false, {
      pendingReasons: ['asset_coverage_missing', 'observation_superseded', 'result_expired'],
      recovery: [
        { chain: 'eth', decode: false, detectAddresses: ['0xabc'], refresh: true },
        { chain: 'base', decode: false, detectAddresses: [], refresh: true },
      ],
    }));
    const accounts = [{ address: '0xabc', chain: 'eth' }, { address: '0xdef', chain: 'base' }];
    recovery.accounts.mockReturnValueOnce(accounts);
    const wrapper = mountView();
    await flushPromises();
    await wrapper.get('[data-testid="reconciliation-check-now"]').trigger('click');
    await flushPromises();
    expect(recovery.accounts).toHaveBeenCalledWith(['eth', 'base']);
    expect(recovery.sync).toHaveBeenCalledWith({ payload: { accounts }, userInitiated: true });
    expect(recovery.sync).toHaveBeenCalledAfter(recovery.refresh);
    expect(detectMock).toHaveBeenCalledAfter(recovery.sync);
    expect(recovery.refresh).toHaveBeenCalledWith({ blockchain: 'eth' }, 'user', { detect: true, detectAddresses: ['0xabc'] });
    expect(recovery.refresh).toHaveBeenCalledWith({ blockchain: 'base' }, 'user');
  });

  it('should show the run count even when the latest comparison timestamp did not change', async () => {
    fetchSummary.mockResolvedValue(report(false));
    detectMock.mockResolvedValueOnce({ cancelled: false, compared: 2, conflict: false, success: true });
    const wrapper = mountView();
    await flushPromises();
    await wrapper.get('[data-testid="reconciliation-check-now"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="reconciliation-check-notice"]').text()).toContain('data_issues.reconciliation.check.compared::2');
  });

  it('should show an inline notice counting only pending balances when Check now completes with zero balances compared', async () => {
    const pending = counts({ notCompared: 2, pending: 3 });
    fetchSummary.mockResolvedValue(report(false, {
      accounts: [account({ counts: pending, lastComparedAt: null })],
      bucketsTotal: 5,
      totals: pending,
    }));

    const wrapper = mountView({ rui: true });
    await flushPromises();

    expect(wrapper.find('[data-testid="reconciliation-check-notice"]').exists()).toBe(false);
    await wrapper.get('[data-testid="reconciliation-check-now"]').trigger('click');
    await flushPromises();

    const notice = wrapper.get('[data-testid="reconciliation-check-notice"]');
    expect(notice.text()).toContain('data_issues.reconciliation.check.no_balances_compared::3');
  });

  it('should not show the zero-compared notice when only unsupported notCompared buckets remain', async () => {
    const unsupportedOnly = counts({ notCompared: 5, pending: 0 });
    fetchSummary.mockResolvedValue(report(false, {
      accounts: [account({ counts: unsupportedOnly, isExchange: true, lastComparedAt: null })],
      bucketsTotal: 5,
      totals: unsupportedOnly,
    }));

    const wrapper = mountView({ rui: true });
    await flushPromises();

    await wrapper.get('[data-testid="reconciliation-check-now"]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid="reconciliation-check-notice"]').exists()).toBe(false);
  });

  it('should not show the zero-compared notice when Check now is cancelled or the post-check refresh fails', async () => {
    const pending = counts({ pending: 3 });
    fetchSummary.mockResolvedValueOnce(report(false, {
      accounts: [account({ counts: pending, lastComparedAt: null })],
      bucketsTotal: 3,
      totals: pending,
    }));

    const wrapper = mountView({ rui: true });
    await flushPromises();

    detectMock.mockResolvedValueOnce({ cancelled: true, conflict: false, success: true });
    fetchSummary.mockResolvedValueOnce(report(false, {
      accounts: [account({ counts: pending, lastComparedAt: null })],
      bucketsTotal: 3,
      totals: pending,
    }));
    await wrapper.get('[data-testid="reconciliation-check-now"]').trigger('click');
    await flushPromises();
    expect(wrapper.find('[data-testid="reconciliation-check-notice"]').exists()).toBe(false);

    detectMock.mockResolvedValueOnce({ cancelled: false, conflict: false, success: true });
    fetchSummary.mockRejectedValueOnce(new FetchError('[GET] "http://127.0.0.1/api": <no response>'));
    await wrapper.get('[data-testid="reconciliation-check-now"]').trigger('click');
    await flushPromises();
    expect(wrapper.find('[data-testid="reconciliation-check-notice"]').exists()).toBe(false);
  });

  it('should not rewrite the route query from a filter sync still pending when the view goes away', async () => {
    const globalReport = report(false);
    fetchSummary.mockResolvedValue(globalReport);

    await useRouter().replace({ query: { asset: 'USDC' } });
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const wrapper = mountView();
      await flushPromises();

      // clearing the filters also schedules the debounced filter sync
      await wrapper.get('[data-testid="reconciliation-clear-filters"]').trigger('click');
      await flushPromises();
      wrapper.unmount();

      await useRouter().replace({ query: { asset: 'DAI' } });
      await vi.advanceTimersByTimeAsync(300); // past the debounce
      await flushPromises();

      expect(useRouter().currentRoute.value.query).toEqual({ asset: 'DAI' });
    }
    finally {
      vi.useRealTimers();
    }
  });

  it('should show a single waiting state with zero account toggles for an unchecked empty report', async () => {
    const emptyAccounts = Array.from({ length: 5 }, (_, index) => account({
      counts: counts(),
      lastComparedAt: null,
      lastEventTs: null,
      locationLabel: `0x${(index + 1).toString(16).padStart(40, '0')}`,
    }));
    const emptyReport = report(false, {
      accounts: emptyAccounts,
      bucketsTotal: 0,
      processing: true,
      totals: counts(),
    });
    fetchSummary.mockResolvedValue(emptyReport);

    const wrapper = mountView({ seed: emptyReport, stubTable: false });
    await flushPromises();

    const waiting = wrapper.get('[data-testid="reconciliation-never-checked"]');
    expect(waiting.text()).toContain('data_issues.reconciliation.empty.waiting_processing');
    expect(wrapper.find('[data-testid="reconciliation-table"]').exists()).toBe(false);
    expect(wrapper.findAll('[data-testid="reconciliation-account-toggle"]')).toHaveLength(0);

    const idleReport = { ...emptyReport, processing: false };
    fetchSummary.mockResolvedValue(idleReport);
    const [[reload]] = vi.mocked(useDataIssuesAutoReload).mock.calls;
    await reload();
    await flushPromises();

    expect(wrapper.get('[data-testid="reconciliation-never-checked"]').text())
      .toContain('data_issues.reconciliation.empty.waiting_no_balances');
    expect(wrapper.findAll('[data-testid="reconciliation-account-toggle"]')).toHaveLength(0);
  });

  it('should suppress zero-bucket accounts when balances exist while retaining unchecked, blocked, and live-only holdings and accurate footer counts', async () => {
    const emptyAcc = account({
      counts: counts(),
      lastComparedAt: 100,
      lastEventTs: null,
      locationLabel: '0x0000000000000000000000000000000000000001',
    });
    const uncheckedAcc = account({
      counts: counts({ pending: 2 }),
      lastComparedAt: null,
      locationLabel: '0x0000000000000000000000000000000000000002',
    });
    const blockedAcc = account({
      counts: counts({ blocked: 1 }),
      lastComparedAt: null,
      locationLabel: '0x0000000000000000000000000000000000000003',
    });
    const liveOnlyAcc = account({
      counts: counts({ mismatch: 1 }),
      lastComparedAt: 100,
      lastEventTs: null,
      locationLabel: '0x0000000000000000000000000000000000000004',
    });
    const mixedReport = report(false, {
      accounts: [emptyAcc, uncheckedAcc, blockedAcc, liveOnlyAcc],
      bucketsTotal: 4,
      totals: counts({ blocked: 1, mismatch: 1, pending: 2 }),
    });
    fetchSummary.mockResolvedValue(mixedReport);

    const wrapper = mountView({ seed: mixedReport, stubTable: false });
    await flushPromises();

    // Default attention view shows blocked + live-only mismatch, and footer counts only the 1 non-empty hidden account
    expect(wrapper.findAll('[data-testid="reconciliation-account-toggle"]')).toHaveLength(2);
    expect(wrapper.get('[data-testid="reconciliation-hidden-footer"]').text())
      .toContain('data_issues.reconciliation.footer.accounts::1');

    await wrapper.get('[data-testid="reconciliation-show-all"]').trigger('click');
    await flushPromises();

    // All balances view shows unchecked + blocked + live-only, suppressing the zero-bucket account
    const toggles = wrapper.findAll('[data-testid="reconciliation-account-toggle"]');
    expect(toggles).toHaveLength(3);
    for (const toggle of toggles)
      expect(toggle.attributes('disabled')).toBeUndefined();
  });

  it('should evict loaded details for zero-bucket accounts instead of refetching them on refresh', async () => {
    const mismatchAcc = account({
      counts: counts({ mismatch: 1 }),
      locationLabel: '0x0000000000000000000000000000000000000001',
    });
    const drainedAcc = account({
      counts: counts(),
      locationLabel: '0x0000000000000000000000000000000000000001',
    });
    const initialReport = report(false, {
      accounts: [mismatchAcc],
      bucketsTotal: 1,
      totals: counts({ mismatch: 1 }),
    });
    const drainedReport = report(false, {
      accounts: [drainedAcc],
      bucketsTotal: 0,
      totals: counts(),
    });
    fetchSummary.mockResolvedValueOnce(initialReport).mockResolvedValueOnce(drainedReport);
    fetchAccount.mockResolvedValue(accountReport({ ...mismatchAcc, buckets: [], pagination: { limit: 50, offset: 0, total: 0 } }));

    const wrapper = mountView();
    await flushPromises();
    wrapper.getComponent({ name: 'ReconciliationTable' }).vm.$emit('expand', mismatchAcc);
    await flushPromises();
    expect(useBucketReconciliationStore().accountState(reconciliationAccountKey('ethereum', mismatchAcc.locationLabel))).toBeDefined();

    fetchAccount.mockClear();
    const reload = vi.mocked(useDataIssuesAutoReload).mock.calls[0]?.[0];
    expect(reload).toBeDefined();
    await reload?.();
    await flushPromises();

    expect(fetchAccount).not.toHaveBeenCalled();
    expect(useBucketReconciliationStore().accountState(reconciliationAccountKey('ethereum', mismatchAcc.locationLabel))).toBeUndefined();
  });
});
