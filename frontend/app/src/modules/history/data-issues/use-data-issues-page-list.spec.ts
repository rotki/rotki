import type { ParamSource } from '@/modules/core/table/param-sources';
import type { ChangeSource } from '@/modules/core/table/use-change-intent';
import type { UrlState } from '@/modules/core/table/use-url-state-sync';
import type { DataIssuesProcessingSnapshot } from '@/modules/history/data-issues/use-data-issues-health';
import { withSetup } from '@test/utils/with-setup';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ref, type Ref, toValue } from 'vue';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { DEFAULT_LIST_STATES, IssueState, NON_TERMINAL_STATES } from '@/modules/history/data-issues/constants';
import { DataIssuesPnlScopeKeys, type Filters } from '@/modules/history/data-issues/data-issue-filter-keys';
import { isManualOnlyFilter } from '@/modules/history/data-issues/data-issues-panel-utils';
import { useDataIssuesPageList } from '@/modules/history/data-issues/use-data-issues-page-list';

interface CapturedTableOptions {
  filters?: Ref<Filters>;
  params?: ParamSource[];
  urlState?: UrlState;
}

const captured: CapturedTableOptions = {};
const markUserIntentSpy = vi.fn();
const setFilterSpy = vi.fn<(next: Filters, source?: ChangeSource) => void>();
const refetchSpy = vi.fn().mockResolvedValue(undefined);
const refreshSummarySpy = vi.fn().mockResolvedValue(undefined);
const refreshHealthSpy = vi.fn().mockResolvedValue(undefined);
const processNowSpy = vi.fn().mockResolvedValue(undefined);
const baselineTotalRef = ref<number>(0);
const summaryFailedRef = ref<boolean>(false);
const isHealthCurrentRef = ref<boolean>(true);
const isWaitingForProcessingRef = ref<boolean>(false);
const healthFailedRef = ref<boolean>(false);
const processingStatusRef = ref<DataIssuesProcessingSnapshot>({
  active: false,
  failed: false,
  hasCompletedFirstPass: true,
  notStarted: false,
  pendingDecodingCount: 0,
});

vi.mock('vue-router', () => ({
  useRouter: (): Record<string, unknown> => ({ push: vi.fn() }),
}));

vi.mock('@/modules/core/table/use-server-table', () => ({
  useServerTable: (options: CapturedTableOptions): Record<string, unknown> => {
    captured.filters = options.filters;
    captured.params = options.params;
    captured.urlState = options.urlState;
    const filter = options.filters ?? ref<Filters>({});
    return {
      collection: ref({ data: [], found: 0, limit: 10, total: 0 }),
      error: ref(undefined),
      filter,
      isLoading: ref(false),
      markUserIntent: markUserIntentSpy,
      pagination: ref({}),
      refetch: refetchSpy,
      setFilter: (next: Filters, source?: ChangeSource): void => {
        setFilterSpy(next, source);
        set(filter, next);
      },
    };
  },
}));

vi.mock('@/modules/history/data-issues/use-data-issues', () => ({
  useDataIssues: (): Record<string, unknown> => ({
    dismiss: vi.fn(),
    fetchData: vi.fn(),
    fetchIssue: vi.fn(),
    reopen: vi.fn(),
    resolveManually: vi.fn(),
    retry: vi.fn(),
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issue-fields', () => ({
  useDataIssueFields: (): unknown[] => [],
}));

vi.mock('@/modules/history/data-issues/use-data-issues-summary', () => ({
  useDataIssuesSummary: (): Record<string, unknown> => ({
    baselineTotal: baselineTotalRef,
    confirmedCount: ref(0),
    counts: ref({}),
    dismissInlinePanels: vi.fn(),
    refreshSummary: refreshSummarySpy,
    summaryFailed: summaryFailedRef,
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-health', () => ({
  useDataIssuesHealth: (): Record<string, unknown> => ({
    healthError: ref(undefined),
    healthFailed: healthFailedRef,
    isHealthCurrent: isHealthCurrentRef,
    isWaitingForProcessing: isWaitingForProcessingRef,
    processingStatus: processingStatusRef,
    processNow: processNowSpy,
    refreshHealth: refreshHealthSpy,
  }),
}));

vi.mock(import('@/modules/history/data-issues/use-data-issues-auto-reload'), async importOriginal => ({
  ...await importOriginal(),
  useDataIssuesAutoReload: vi.fn(),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-detection', () => ({
  useDataIssuesDetection: (): Record<string, unknown> => ({
    detect: vi.fn(),
    detectFailure: ref(undefined),
    detecting: ref(false),
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issue-surface-actions', () => ({
  useDataIssueSurfaceActions: (): Record<string, unknown> => ({
    activeRemediationAction: ref(undefined),
    combinedActionFailure: ref(undefined),
    detailBusy: ref(false),
    detailFailure: ref(undefined),
    modelActionBusy: ref(false),
    modelDrawerOpen: ref(false),
    modelEventForm: ref(undefined),
    modelMatchingOpen: ref(false),
    modelPriceUpdate: ref(undefined),
    modelResolveOpen: ref(false),
    modelSelectedIssue: ref(undefined),
    modelSubModalOpen: ref(false),
    onDismiss: vi.fn(),
    onReopen: vi.fn(),
    onResolveConfirm: vi.fn(),
    onResolveRequest: vi.fn(),
    onRetry: vi.fn(),
    openDetail: vi.fn(),
    remediationModalOpen: ref(false),
    resolveFailure: ref(undefined),
    runRemediation: vi.fn(),
  }),
}));

describe('useDataIssuesPageList', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    captured.filters = undefined;
    captured.params = undefined;
    captured.urlState = undefined;
    markUserIntentSpy.mockReset();
    setFilterSpy.mockReset();
    refetchSpy.mockClear();
    refreshSummarySpy.mockClear();
    refreshHealthSpy.mockClear();
    processNowSpy.mockClear();
    set(baselineTotalRef, 0);
    set(summaryFailedRef, false);
    set(isHealthCurrentRef, true);
    set(isWaitingForProcessingRef, false);
    set(healthFailedRef, false);
  });

  it('should treat boolean true and URL string "true" as confirmedActive and drop default open states', () => {
    const { result: list } = withSetup(() => useDataIssuesPageList(true));
    const defaultParam = captured.params?.[0]?.values;

    expect(get(list.confirmedActive)).toBe(false);
    expect(toValue(defaultParam)).toStrictEqual({ state: [...DEFAULT_LIST_STATES] });

    set(captured.filters!, { manualOnly: 'true' });
    expect(get(list.confirmedActive)).toBe(true);
    expect(toValue(defaultParam)).toStrictEqual({});

    set(captured.filters!, { manualOnly: true });
    expect(get(list.confirmedActive)).toBe(true);
    expect(toValue(defaultParam)).toStrictEqual({});
  });

  it('should treat string "false" and undefined as inactive and keep default open states', () => {
    const { result: list } = withSetup(() => useDataIssuesPageList(true));
    const defaultParam = captured.params?.[0]?.values;

    set(captured.filters!, { manualOnly: 'false' });
    expect(get(list.confirmedActive)).toBe(false);
    expect(toValue(defaultParam)).toStrictEqual({ state: [...DEFAULT_LIST_STATES] });

    expect(isManualOnlyFilter('false')).toBe(false);
    expect(isManualOnlyFilter(undefined)).toBe(false);
  });

  it('should preserve only the issue query param in keep and register PnL scope as a to-both ParamSource', () => {
    withSetup(() => useDataIssuesPageList(true));
    expect(captured.urlState).toStrictEqual({ keep: ['issue'], mode: 'route' });
    expect(captured.params?.[1]?.to).toBe('both');

    withSetup(() => useDataIssuesPageList(() => false));
    expect(captured.urlState).toStrictEqual({ mode: 'none' });
  });

  it('should forward PnL scope params, default to non-terminal states, and clear scope synchronously on clearPnlScope, clearFilters, or terminal states', () => {
    const { result: list } = withSetup(() => useDataIssuesPageList(true));
    const defaultParam = captured.params?.[0]?.values;
    const scopeSource = captured.params?.[1];
    const applyScopedQuery = (): void => {
      scopeSource?.fromQuery?.({
        [DataIssuesPnlScopeKeys.END]: '1704067199',
        [DataIssuesPnlScopeKeys.SCOPE]: 'true',
        [DataIssuesPnlScopeKeys.START]: '1672531200',
      });
    };

    applyScopedQuery();
    expect(get(list.hasActiveFilters)).toBe(true);
    expect(toValue(defaultParam)).toStrictEqual({ state: [...NON_TERMINAL_STATES] });
    expect(toValue(scopeSource?.values)).toStrictEqual({
      pnlFromTimestamp: 1672531200,
      pnlReportScope: true,
      pnlToTimestamp: 1704067199,
    });

    list.selectState(IssueState.OPEN);
    expect(get(list.pnlScope)).toStrictEqual({ fromTimestamp: 1672531200, toTimestamp: 1704067199 });

    list.selectState(IssueState.RESOLVED);
    expect(get(list.pnlScope)).toBeUndefined();

    applyScopedQuery();
    list.selectConfirmed();
    expect(get(list.pnlScope)).toBeUndefined();

    applyScopedQuery();
    list.clearFilters();
    expect(get(list.pnlScope)).toBeUndefined();

    applyScopedQuery();
    list.clearPnlScope();
    expect(markUserIntentSpy).toHaveBeenCalledOnce();
    expect(get(list.pnlScope)).toBeUndefined();
  });

  it('should mark selectState, selectConfirmed, and clearFilters updates as user intent so the URL stays in sync', () => {
    const { result: list } = withSetup(() => useDataIssuesPageList(true));
    set(captured.filters!, { manualOnly: 'true' });

    list.selectState(IssueState.OPEN);
    expect(setFilterSpy).toHaveBeenLastCalledWith({ state: [IssueState.OPEN] }, 'user');

    list.selectConfirmed();
    expect(setFilterSpy).toHaveBeenLastCalledWith({ manualOnly: true }, 'user');

    list.clearFilters();
    expect(setFilterSpy).toHaveBeenLastCalledWith({}, 'user');
  });

  it('should wait for all post-processing reads even if an earlier refresh finishes first', async () => {
    const { result: list } = withSetup(() => useDataIssuesPageList(true));
    await list.reloadAll();
    expect(get(list.isAllClear)).toBe(true);

    const earlier = list.reloadAll();
    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await earlier;
    expect(get(list.isAllClear)).toBe(false);
    const latest = list.reloadAll();
    expect(get(list.isSummaryReady)).toBe(false);
    await latest;
    expect(get(list.isAllClear)).toBe(true);
  });

  it('should require a completed current health check before affirming all clear and keep existing issues visible during refreshes', async () => {
    set(isHealthCurrentRef, false);
    set(isWaitingForProcessingRef, true);
    const { result: list } = withSetup(() => useDataIssuesPageList(true));

    // Before initial reload settles, neither all-clear nor summary-ready nor waiting screen affirms health.
    expect(get(list.isAllClear)).toBe(false);
    expect(get(list.isSummaryReady)).toBe(false);
    expect(get(list.showWaitingForProcessing)).toBe(false);

    await list.reloadAll();
    expect(refetchSpy).toHaveBeenCalledOnce();
    expect(refreshSummarySpy).toHaveBeenCalledOnce();
    expect(refreshHealthSpy).toHaveBeenCalledOnce();

    // Unprocessed / during pass with zero issues: show waiting screen, never all clear.
    expect(get(list.isAllClear)).toBe(false);
    expect(get(list.isSummaryReady)).toBe(false);
    expect(get(list.showWaitingForProcessing)).toBe(true);

    // Later refresh with existing issues: keep issues visible (no full-page waiting screen), still not all clear.
    set(baselineTotalRef, 3);
    expect(get(list.showWaitingForProcessing)).toBe(false);
    expect(get(list.isAllClear)).toBe(false);
    expect(get(list.isSummaryReady)).toBe(false);

    // Completed, current pass with zero issues: now affirm health.
    set(baselineTotalRef, 0);
    set(isWaitingForProcessingRef, false);
    set(isHealthCurrentRef, true);
    expect(get(list.showWaitingForProcessing)).toBe(false);
    expect(get(list.isSummaryReady)).toBe(true);
    expect(get(list.isAllClear)).toBe(true);
  });
});
