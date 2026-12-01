import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { ReportReadiness } from '@/modules/reports/readiness-types';
import { flushPromises, mount } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { FetchError } from 'ofetch';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { hasTag } from 'plainfp/tagged';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, ref, type Ref } from 'vue';
import { RequestCancelledError } from '@/modules/core/api/request-queue/errors';
import { isUnreachable } from '@/modules/core/api/request-result';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import { useReportReadiness } from '@/modules/reports/use-report-readiness';

const spies = vi.hoisted(() => {
  const autoReload: { callback?: () => Promise<void> } = {};
  return {
    autoReload,
    enabled: true,
    fetchReportReadiness: vi.fn(),
    listIssues: vi.fn(),
    refreshSummary: vi.fn().mockResolvedValue(undefined),
    useDataIssuesAutoReload: vi.fn((callback: () => Promise<void>) => {
      autoReload.callback = callback;
    }),
  };
});

vi.mock('@/modules/core/common/feature-flags', () => ({
  isAccountingUpdateEnabled: (): boolean => spies.enabled,
}));

vi.mock('@/modules/reports/use-reports-api', () => ({
  useReportsApi: (): Record<string, unknown> => ({
    fetchReportReadiness: spies.fetchReportReadiness,
  }),
}));

vi.mock('@/modules/history/data-issues/api/use-data-issues-api', () => ({
  useDataIssuesApi: (): Record<string, unknown> => ({
    listIssues: spies.listIssues,
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-auto-reload', () => ({
  useDataIssuesAutoReload: spies.useDataIssuesAutoReload,
}));

vi.mock('@/modules/history/data-issues/use-data-issues-summary', () => ({
  useDataIssuesSummary: (): Record<string, unknown> => ({
    refreshSummary: spies.refreshSummary,
  }),
}));

interface Deferred<T> {
  promise: Promise<T>;
  reject: (error: unknown) => void;
  resolve: (value: T) => void;
}

function createDeferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, reject, resolve };
}

function createReadiness(overrides: Partial<ReportReadiness> = {}): ReportReadiness {
  return {
    evaluatedThroughTs: 200000,
    numUnpricedEvents: 0,
    numUnruledEvents: 0,
    openIssuesByKind: {},
    openIssuesCount: 0,
    ready: true,
    stale: false,
    ...overrides,
  };
}

function createIssue(overrides: Partial<DataIssue> = {}): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: 1,
    groupIdentifier: 'g-1',
    id: 1,
    kind: IssueKind.MISSING_PRICE,
    location: 'ethereum',
    locationLabel: null,
    payload: { amount: '1', direction: 'spend', eventIdentifier: 1, groupIdentifier: 'g-1', toAsset: 'USD' },
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    suggestedActions: [],
    tsEnd: 1710000000000,
    tsStart: 1710000000000,
    ...overrides,
  };
}

interface MountedReadiness {
  end: Ref<number | undefined>;
  start: Ref<number | undefined>;
  state: ReturnType<typeof useReportReadiness>;
}

function mountComposable(startTs?: number, endTs?: number): MountedReadiness {
  let result!: ReturnType<typeof useReportReadiness>;
  const start = ref(startTs);
  const end = ref(endTs);
  const Host = defineComponent({
    setup(): () => null {
      result = useReportReadiness({ endTs: end, startTs: start });
      return () => null;
    },
  });
  mount(Host, { global: { plugins: [createPinia()] } });
  return { end, start, state: result };
}

describe('useReportReadiness', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    spies.fetchReportReadiness.mockReset();
    spies.listIssues.mockReset();
    spies.autoReload.callback = undefined;
    spies.enabled = true;
    spies.refreshSummary.mockResolvedValue(undefined);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('should skip API requests and auto-reload registration when the accounting update feature flag is off', async () => {
    spies.enabled = false;
    const { state } = mountComposable(100, 200);
    await flushPromises();

    expect(get(state.loading)).toBe(false);
    expect(spies.fetchReportReadiness).not.toHaveBeenCalled();
    expect(spies.listIssues).not.toHaveBeenCalled();
    expect(spies.useDataIssuesAutoReload).not.toHaveBeenCalled();
  });

  it('should fetch readiness on mount and lazily load grouped open issues when expanded', async () => {
    const readiness = createReadiness({
      evaluatedThroughTs: 200000,
      numUnpricedEvents: 1,
      numUnruledEvents: 3,
      openIssuesByKind: { [IssueKind.MISSING_COST_BASIS]: 1, [IssueKind.MISSING_PRICE]: 2 },
      openIssuesCount: 3,
      ready: false,
    });
    spies.fetchReportReadiness.mockResolvedValue(readiness);
    spies.listIssues.mockResolvedValue(ok({
      data: [
        createIssue({ id: 1, kind: IssueKind.MISSING_PRICE, payload: { amount: '2', direction: 'spend', eventIdentifier: 1, groupIdentifier: 'g', toAsset: 'USD' } }),
        createIssue({ id: 2, kind: IssueKind.MISSING_PRICE, payload: { amount: '10', direction: 'spend', eventIdentifier: 2, groupIdentifier: 'g', toAsset: 'USD' } }),
        createIssue({ id: 3, kind: IssueKind.MISSING_COST_BASIS, payload: { coveredAmount: '0', eventIdentifier: 3, fallbackBasis: '0', groupIdentifier: 'g', requestedAmount: '5', uncoveredAmount: '5' } }),
      ],
      found: 3,
      limit: 100,
      total: 3,
    }));

    const { state } = mountComposable(100, 200);
    await flushPromises();

    expect(spies.fetchReportReadiness).toHaveBeenCalledWith({ fromTimestamp: 100, toTimestamp: 200 });
    expect(spies.listIssues).not.toHaveBeenCalled();
    expect(spies.refreshSummary).not.toHaveBeenCalled();

    set(state.modelExpanded, true);
    await flushPromises();

    expect(spies.listIssues).toHaveBeenCalledWith(expect.objectContaining({
      toTimestamp: 200000,
    }));
    const groups = get(state.groupedIssues);
    expect(groups.map(group => group.kind)).toStrictEqual([IssueKind.MISSING_PRICE, IssueKind.MISSING_COST_BASIS]);
    // Higher impact item (amount 10) sorted before smaller item (amount 2)
    expect(groups[0]?.issues.map(issue => issue.id)).toStrictEqual([2, 1]);
  });

  it('should convert endTs seconds to milliseconds when evaluatedThroughTs is null', async () => {
    spies.fetchReportReadiness.mockResolvedValue(createReadiness({
      evaluatedThroughTs: null,
      openIssuesByKind: { [IssueKind.MISSING_PRICE]: 1 },
      openIssuesCount: 1,
      ready: false,
    }));
    spies.listIssues.mockResolvedValue(ok({
      data: [createIssue({ id: 1 })],
      found: 1,
      limit: 100,
      total: 1,
    }));

    const { state } = mountComposable(100, 1700000000);
    await flushPromises();
    set(state.modelExpanded, true);
    await flushPromises();

    expect(spies.listIssues).toHaveBeenCalledWith(expect.objectContaining({
      toTimestamp: 1700000000000,
    }));
  });

  it('should ignore superseded out-of-order readiness responses and keep loading until the latest settles', async () => {
    const first = createDeferred<ReportReadiness>();
    const second = createDeferred<ReportReadiness>();
    spies.fetchReportReadiness
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const { state } = mountComposable(100, 200);
    expect(get(state.loading)).toBe(true);

    const secondRefresh = state.refresh();
    expect(get(state.loading)).toBe(true);

    // First (superseded) request resolves before second: must be ignored and keep loading true.
    first.resolve(createReadiness({ evaluatedThroughTs: 999000, openIssuesCount: 9, ready: false }));
    await flushPromises();
    expect(get(state.readiness)).toBeUndefined();
    expect(get(state.loading)).toBe(true);

    // Latest request resolves: state updates and loading clears.
    const latestReadiness = createReadiness({ evaluatedThroughTs: 200000, openIssuesCount: 0, ready: true });
    second.resolve(latestReadiness);
    await secondRefresh;
    await flushPromises();

    expect(get(state.readiness)).toStrictEqual(latestReadiness);
    expect(get(state.loading)).toBe(false);
  });

  it('should not let an older readiness response overwrite a newer response that resolved first', async () => {
    const first = createDeferred<ReportReadiness>();
    const second = createDeferred<ReportReadiness>();
    spies.fetchReportReadiness
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const { state } = mountComposable(100, 200);
    const secondRefresh = state.refresh();

    const latestReadiness = createReadiness({ evaluatedThroughTs: 200000, openIssuesCount: 0, ready: true });
    second.resolve(latestReadiness);
    await secondRefresh;
    await flushPromises();

    first.resolve(createReadiness({ evaluatedThroughTs: 999000, openIssuesCount: 5, ready: false }));
    await flushPromises();

    expect(get(state.readiness)).toStrictEqual(latestReadiness);
    expect(get(state.loading)).toBe(false);
  });

  it('should ignore superseded listIssues responses and keep issuesLoading true until the latest settles', async () => {
    spies.fetchReportReadiness.mockResolvedValue(createReadiness({
      evaluatedThroughTs: 200000,
      openIssuesByKind: { [IssueKind.MISSING_PRICE]: 1 },
      openIssuesCount: 1,
      ready: false,
    }));
    const firstList = createDeferred<ReturnType<typeof ok<{ data: DataIssue[]; found: number; limit: number; total: number }>>>();
    const secondList = createDeferred<ReturnType<typeof ok<{ data: DataIssue[]; found: number; limit: number; total: number }>>>();
    spies.listIssues
      .mockReturnValueOnce(firstList.promise)
      .mockReturnValueOnce(secondList.promise);

    const { state } = mountComposable(100, 200);
    await flushPromises();

    set(state.modelExpanded, true);
    await flushPromises();
    expect(get(state.issuesLoading)).toBe(true);

    // Trigger a second refresh while the first listIssues is still in flight.
    const secondRefresh = state.refresh();
    await flushPromises();

    firstList.resolve(ok({ data: [createIssue({ id: 10 })], found: 1, limit: 100, total: 1 }));
    await flushPromises();
    expect(get(state.groupedIssues)).toStrictEqual([]);
    expect(get(state.issuesLoading)).toBe(true);

    secondList.resolve(ok({ data: [createIssue({ id: 20 })], found: 1, limit: 100, total: 1 }));
    await secondRefresh;
    await flushPromises();

    expect(get(state.issuesLoading)).toBe(false);
    expect(get(state.groupedIssues)[0]?.issues.map(issue => issue.id)).toStrictEqual([20]);
  });

  it('should skip loadIssues when loadReadiness fails during refresh', async () => {
    spies.fetchReportReadiness
      .mockResolvedValueOnce(createReadiness({
        evaluatedThroughTs: 200000,
        openIssuesByKind: { [IssueKind.MISSING_PRICE]: 1 },
        openIssuesCount: 1,
        ready: false,
      }))
      .mockRejectedValueOnce(new Error('backend down'));
    spies.listIssues.mockResolvedValue(ok({
      data: [createIssue({ id: 1 })],
      found: 1,
      limit: 100,
      total: 1,
    }));

    const { state } = mountComposable(100, 200);
    await flushPromises();
    set(state.modelExpanded, true);
    await flushPromises();
    expect(spies.listIssues).toHaveBeenCalledTimes(1);

    await state.refresh();
    await flushPromises();

    expect(get(state.error)).toBeInstanceOf(Error);
    expect(spies.listIssues).toHaveBeenCalledTimes(1);
  });

  it('should clear stale issues immediately when the period range changes without calling refreshSummary', async () => {
    vi.useFakeTimers();
    spies.fetchReportReadiness
      .mockResolvedValueOnce(createReadiness({
        evaluatedThroughTs: 200000,
        openIssuesByKind: { [IssueKind.MISSING_PRICE]: 1 },
        openIssuesCount: 1,
        ready: false,
      }))
      .mockResolvedValueOnce(createReadiness({
        evaluatedThroughTs: 300000,
        openIssuesByKind: { [IssueKind.MISSING_COST_BASIS]: 1 },
        openIssuesCount: 1,
        ready: false,
      }));
    spies.listIssues
      .mockResolvedValueOnce(ok({
        data: [createIssue({ id: 1, kind: IssueKind.MISSING_PRICE })],
        found: 1,
        limit: 100,
        total: 1,
      }))
      .mockResolvedValueOnce(ok({
        data: [createIssue({ id: 2, kind: IssueKind.MISSING_COST_BASIS })],
        found: 1,
        limit: 100,
        total: 1,
      }));

    const { end, state } = mountComposable(100, 200);
    await flushPromises();
    set(state.modelExpanded, true);
    await flushPromises();
    expect(get(state.groupedIssues).map(group => group.kind)).toStrictEqual([IssueKind.MISSING_PRICE]);

    // Switching the period clears prior-period rows immediately before the debounce fires.
    set(end, 300);
    await flushPromises();
    expect(get(state.groupedIssues)).toStrictEqual([]);

    vi.advanceTimersByTime(250);
    await flushPromises();

    expect(get(state.groupedIssues).map(group => group.kind)).toStrictEqual([IssueKind.MISSING_COST_BASIS]);
    expect(spies.refreshSummary).not.toHaveBeenCalled();
  });

  it('should refresh the shared data-issues summary when auto-reload triggers', async () => {
    spies.fetchReportReadiness.mockResolvedValue(createReadiness());

    mountComposable(100, 200);
    await flushPromises();

    expect(spies.useDataIssuesAutoReload).toHaveBeenCalledTimes(1);
    expect(spies.refreshSummary).not.toHaveBeenCalled();

    await spies.autoReload.callback?.();
    await flushPromises();

    expect(spies.refreshSummary).toHaveBeenCalledTimes(1);
    expect(spies.fetchReportReadiness).toHaveBeenCalledTimes(2);
  });

  it('should ignore cancelled readiness and issue-list requests without setting errors', async () => {
    const cancelError = new RequestCancelledError('Session ended');
    spies.fetchReportReadiness
      .mockRejectedValueOnce(cancelError)
      .mockResolvedValueOnce(createReadiness({
        evaluatedThroughTs: 200000,
        openIssuesByKind: { [IssueKind.MISSING_PRICE]: 1 },
        openIssuesCount: 1,
        ready: false,
      }));
    spies.listIssues.mockResolvedValueOnce(err({
      cause: cancelError,
      message: 'Session ended',
      type: 'network',
    }));

    const { state } = mountComposable(100, 200);
    await flushPromises();

    expect(get(state.error)).toBeUndefined();
    expect(get(state.loading)).toBe(false);

    await state.refresh();
    set(state.modelExpanded, true);
    await flushPromises();

    expect(get(state.issuesError)).toBeUndefined();
    expect(get(state.issuesLoading)).toBe(false);
  });

  it('should emit groups for every non-zero openIssuesByKind even when omitted from the 100-issue page', async () => {
    spies.fetchReportReadiness.mockResolvedValue(createReadiness({
      evaluatedThroughTs: 200000,
      openIssuesByKind: {
        [IssueKind.MISSING_COST_BASIS]: 5,
        [IssueKind.MISSING_PRICE]: 120,
      },
      openIssuesCount: 125,
      ready: false,
    }));
    spies.listIssues.mockResolvedValue(ok({
      data: [createIssue({ id: 1, kind: IssueKind.MISSING_PRICE })],
      found: 125,
      limit: 100,
      total: 125,
    }));

    const { state } = mountComposable(100, 200);
    await flushPromises();
    set(state.modelExpanded, true);
    await flushPromises();

    const groups = get(state.groupedIssues);
    expect(groups.map(group => ({ count: group.totalCount, kind: group.kind, shown: group.issues.length }))).toStrictEqual([
      { count: 120, kind: IssueKind.MISSING_PRICE, shown: 1 },
      { count: 5, kind: IssueKind.MISSING_COST_BASIS, shown: 0 },
    ]);
  });

  it('should ignore an in-flight readiness response that settles during the range-change debounce window', async () => {
    vi.useFakeTimers();
    const first = createDeferred<ReportReadiness>();
    const second = createDeferred<ReportReadiness>();
    spies.fetchReportReadiness
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const { end, state } = mountComposable(100, 200);
    expect(get(state.loading)).toBe(true);

    set(end, 300);
    await flushPromises();
    expect(get(state.loading)).toBe(true);

    // Stale in-flight readiness resolves during the 200ms debounce window: must be ignored.
    first.resolve(createReadiness({ evaluatedThroughTs: 200000, openIssuesCount: 5, ready: false }));
    await flushPromises();
    expect(get(state.readiness)).toBeUndefined();
    expect(get(state.loading)).toBe(true);
    expect(spies.fetchReportReadiness).toHaveBeenCalledTimes(1);

    vi.advanceTimersByTime(250);
    await flushPromises();
    expect(spies.fetchReportReadiness).toHaveBeenCalledTimes(2);
    expect(spies.fetchReportReadiness).toHaveBeenLastCalledWith({ fromTimestamp: 100, toTimestamp: 300 });

    const nextReadiness = createReadiness({ evaluatedThroughTs: 300000, openIssuesCount: 0, ready: true });
    second.resolve(nextReadiness);
    await flushPromises();

    expect(get(state.readiness)).toStrictEqual(nextReadiness);
    expect(get(state.loading)).toBe(false);
  });

  it('should immediately enter loading and clear previous error on range change when enabled, and stay idle when disabled', async () => {
    vi.useFakeTimers();
    spies.fetchReportReadiness.mockRejectedValueOnce(new Error('backend down'));

    const { end, state } = mountComposable(100, 200);
    await flushPromises();
    expect(get(state.loading)).toBe(false);
    expect(get(state.error)).toBeInstanceOf(Error);

    set(end, 300);
    await flushPromises();
    expect(get(state.loading)).toBe(true);
    expect(get(state.error)).toBeUndefined();

    spies.enabled = false;
    const disabled = mountComposable(100, 200);
    set(disabled.end, 300);
    await flushPromises();
    expect(get(disabled.state.loading)).toBe(false);
  });

  it('should store listIssues failures as RequestFailure so unreachable backend errors are detected', async () => {
    const unreachableError = new FetchError('[GET] "http://localhost:4242/api/1/data_issues": <no response>');
    spies.fetchReportReadiness.mockResolvedValue(createReadiness({
      evaluatedThroughTs: 200000,
      openIssuesByKind: { [IssueKind.MISSING_PRICE]: 1 },
      openIssuesCount: 1,
      ready: false,
    }));
    spies.listIssues.mockResolvedValueOnce(err({
      cause: unreachableError,
      message: unreachableError.message,
      type: 'network',
    }));

    const { state } = mountComposable(100, 200);
    await flushPromises();
    set(state.modelExpanded, true);
    await flushPromises();

    const issuesError = get(state.issuesError);
    expect(hasTag(issuesError, 'RequestFailed')).toBe(true);
    expect(isUnreachable(issuesError)).toBe(true);
  });

  it('should skip fetching and clear loading, error, and issues when the custom range is inverted', async () => {
    vi.useFakeTimers();
    spies.fetchReportReadiness.mockResolvedValueOnce(createReadiness({
      evaluatedThroughTs: 200000,
      openIssuesByKind: { [IssueKind.MISSING_PRICE]: 1 },
      openIssuesCount: 1,
      ready: false,
    }));
    spies.listIssues.mockResolvedValueOnce(ok({
      data: [createIssue({ id: 1 })],
      found: 1,
      limit: 100,
      total: 1,
    }));

    const { start, state } = mountComposable(100, 200);
    await flushPromises();
    set(state.modelExpanded, true);
    await flushPromises();
    expect(get(state.groupedIssues)).toHaveLength(1);

    set(start, 300);
    await flushPromises();
    expect(get(state.loading)).toBe(true);
    expect(get(state.groupedIssues)).toStrictEqual([]);

    vi.advanceTimersByTime(250);
    await flushPromises();

    expect(spies.fetchReportReadiness).toHaveBeenCalledTimes(1);
    expect(get(state.loading)).toBe(false);
    expect(get(state.error)).toBeUndefined();
    expect(get(state.groupedIssues)).toStrictEqual([]);
  });
});
