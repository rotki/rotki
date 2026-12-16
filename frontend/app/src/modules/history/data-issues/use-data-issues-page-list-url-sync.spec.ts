import type { DataIssue, DataIssuesRequestPayload } from '@/modules/history/data-issues/schemas';
import { flushPromises, mount } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, type MaybeRef } from 'vue';
import { createMemoryHistory, createRouter, type Router } from 'vue-router';
import { DEFAULT_LIST_STATES, IssueKind, IssueState, NON_TERMINAL_STATES } from '@/modules/history/data-issues/constants';
import { DataIssuesPnlScopeKeys } from '@/modules/history/data-issues/data-issue-filter-keys';
import { useDataIssuesPageList } from '@/modules/history/data-issues/use-data-issues-page-list';

const fetchDataSpy = vi.fn<(payload: MaybeRef<DataIssuesRequestPayload>) => Promise<ReturnType<typeof ok<{ data: DataIssue[]; found: number; limit: number; total: number }>>>>();

vi.unmock('vue-router');

vi.mock('@/modules/history/data-issues/use-data-issues', () => ({
  useDataIssues: (): Record<string, unknown> => ({
    dismiss: vi.fn(),
    fetchData: async (payload: MaybeRef<DataIssuesRequestPayload>): ReturnType<typeof fetchDataSpy> => fetchDataSpy(get(payload)),
    fetchIssue: vi.fn(),
    reopen: vi.fn(),
    resolveManually: vi.fn(),
    retry: vi.fn(),
  }),
}));

vi.mock('@/modules/history/use-history-data-fetching', () => ({
  useHistoryDataFetching: (): Record<string, unknown> => ({
    fetchAssociatedLocations: vi.fn().mockResolvedValue(undefined),
    fetchLocationLabels: vi.fn().mockResolvedValue(undefined),
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-summary', async () => {
  const { ref } = await import('vue');
  return {
    useDataIssuesSummary: (): Record<string, unknown> => ({
      baselineTotal: ref(2),
      confirmedCount: ref(0),
      counts: ref({}),
      dismissInlinePanels: vi.fn(),
      refreshSummary: vi.fn().mockResolvedValue(undefined),
      summaryFailed: ref(false),
    }),
  };
});

vi.mock(import('@/modules/history/data-issues/use-data-issues-auto-reload'), async importOriginal => ({
  ...await importOriginal(),
  useDataIssuesAutoReload: vi.fn(),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-health', async () => {
  const { ref } = await import('vue');
  return {
    useDataIssuesHealth: (): Record<string, unknown> => ({
      healthError: ref(undefined),
      healthFailed: ref(false),
      isHealthCurrent: ref(true),
      isWaitingForProcessing: ref(false),
      processingStatus: ref({ active: false, failed: false, hasCompletedFirstPass: true, notStarted: false, pendingDecodingCount: 0 }),
      processNow: vi.fn(),
      refreshHealth: vi.fn().mockResolvedValue(undefined),
    }),
  };
});

vi.mock('@/modules/history/data-issues/use-data-issues-detection', async () => {
  const { ref } = await import('vue');
  return {
    useDataIssuesDetection: (): Record<string, unknown> => ({
      detect: vi.fn(),
      detectFailure: ref(undefined),
      detecting: ref(false),
    }),
  };
});

vi.mock('@/modules/history/data-issues/use-data-issue-surface-actions', async () => {
  const { ref } = await import('vue');
  return {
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
  };
});

async function mountPageListWithRealRouter(initialPath: string): Promise<{
  list: ReturnType<typeof useDataIssuesPageList>;
  router: Router;
}> {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ component: defineComponent({ template: '<div />' }), path: '/history/data-issues/:tab?' }],
  });
  await router.push(initialPath);
  await router.isReady();

  let list!: ReturnType<typeof useDataIssuesPageList>;
  const Harness = defineComponent({
    setup() {
      list = useDataIssuesPageList(true);
      return {};
    },
    template: '<div />',
  });

  mount(Harness, {
    global: {
      plugins: [createPinia(), router],
    },
  });
  await list.reloadAll();
  await flushPromises();
  return { list, router };
}

function lastFetchedPayload(): DataIssuesRequestPayload {
  const calls = fetchDataSpy.mock.calls;
  const last = calls.at(-1)?.[0];
  if (!last)
    throw new Error('expected fetchData to have been called');
  return get(last);
}

describe('useDataIssuesPageList real URL sync with PnL report scope', () => {
  const scopedUrl = `/history/data-issues/issues?kind=${IssueKind.MISSING_PRICE}&${DataIssuesPnlScopeKeys.SCOPE}=true&${DataIssuesPnlScopeKeys.START}=1672531200&${DataIssuesPnlScopeKeys.END}=1704067199&issue=7`;

  beforeEach(() => {
    setActivePinia(createPinia());
    fetchDataSpy.mockReset();
    fetchDataSpy.mockResolvedValue(ok({ data: [], found: 0, limit: 10, total: 0 }));
  });

  it('should clear only PnL scope keys on standalone clearPnlScope while preserving kind and issue in URL and payload', async () => {
    const { list, router } = await mountPageListWithRealRouter(scopedUrl);

    expect(lastFetchedPayload()).toMatchObject({
      kind: [IssueKind.MISSING_PRICE],
      pnlFromTimestamp: 1672531200,
      pnlReportScope: true,
      pnlToTimestamp: 1704067199,
      state: [...NON_TERMINAL_STATES],
    });

    list.clearPnlScope();
    await flushPromises();

    expect(get(router.currentRoute).query).toMatchObject({
      issue: '7',
      kind: [IssueKind.MISSING_PRICE],
    });
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.SCOPE]).toBeUndefined();
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.START]).toBeUndefined();
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.END]).toBeUndefined();

    const payload = lastFetchedPayload();
    expect(payload.kind).toStrictEqual([IssueKind.MISSING_PRICE]);
    expect(payload.state).toStrictEqual([...DEFAULT_LIST_STATES]);
    expect(payload.pnlReportScope).toBeUndefined();
    expect(payload.pnlFromTimestamp).toBeUndefined();
    expect(payload.pnlToTimestamp).toBeUndefined();
  });

  it('should clear both filters and PnL scope atomically on clearFilters without re-applying kind', async () => {
    const { list, router } = await mountPageListWithRealRouter(scopedUrl);

    list.clearFilters();
    await flushPromises();

    expect(get(router.currentRoute).query.kind).toBeUndefined();
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.SCOPE]).toBeUndefined();
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.START]).toBeUndefined();
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.END]).toBeUndefined();
    expect(get(router.currentRoute).query.issue).toBe('7');

    const payload = lastFetchedPayload();
    expect(payload.kind).toBeUndefined();
    expect(payload.pnlReportScope).toBeUndefined();
    expect(payload.state).toStrictEqual([...DEFAULT_LIST_STATES]);
  });

  it('should drop PnL scope and keep state=resolved on selectState(RESOLVED) while preserving scope on selectState(OPEN)', async () => {
    const { list, router } = await mountPageListWithRealRouter(scopedUrl);

    list.selectState(IssueState.OPEN);
    await flushPromises();

    expect(get(router.currentRoute).query).toMatchObject({
      kind: [IssueKind.MISSING_PRICE],
      [DataIssuesPnlScopeKeys.END]: '1704067199',
      [DataIssuesPnlScopeKeys.SCOPE]: 'true',
      [DataIssuesPnlScopeKeys.START]: '1672531200',
      state: [IssueState.OPEN],
    });
    expect(lastFetchedPayload()).toMatchObject({
      pnlReportScope: true,
      state: [IssueState.OPEN],
    });

    list.selectState(IssueState.RESOLVED);
    await flushPromises();

    expect(get(router.currentRoute).query.state).toStrictEqual([IssueState.RESOLVED]);
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.SCOPE]).toBeUndefined();
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.START]).toBeUndefined();
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.END]).toBeUndefined();

    const payload = lastFetchedPayload();
    expect(payload.state).toStrictEqual([IssueState.RESOLVED]);
    expect(payload.pnlReportScope).toBeUndefined();
  });

  it.each([
    { state: [IssueState.RESOLVED] },
    { state: [IssueState.OPEN, IssueState.DISMISSED] },
    { manualOnly: true },
  ])('should clear the open-only scope when the pill bar selects %o', async (filter) => {
    const { list, router } = await mountPageListWithRealRouter(scopedUrl);
    fetchDataSpy.mockClear();

    set(list.modelFilters, filter);
    await flushPromises();

    expect(fetchDataSpy).toHaveBeenCalledOnce();
    expect(lastFetchedPayload()).toMatchObject(filter);
    expect(lastFetchedPayload().pnlReportScope).toBeUndefined();
    expect(get(router.currentRoute).query.pnlReportScope).toBeUndefined();
  });

  it.each([
    ['state=resolved', { state: [IssueState.RESOLVED] }],
    ['manualOnly=true', { manualOnly: 'true' }],
  ] as const)('should honor %s in a saved link with an incompatible open-only scope', async (query, expected) => {
    const { list } = await mountPageListWithRealRouter(`${scopedUrl}&${query}`);

    expect(get(list.pnlScope)).toBeUndefined();
    expect(lastFetchedPayload().pnlReportScope).toBeUndefined();
    expect(lastFetchedPayload()).toMatchObject(expected);
  });

  it('should restore the scoped page on Back without replacing Forward history', async () => {
    const { list, router } = await mountPageListWithRealRouter(`${scopedUrl}&page=2&limit=10`);
    const scopedPath = get(router.currentRoute).fullPath;
    expect(lastFetchedPayload().offset).toBe(10);

    list.clearPnlScope();
    await flushPromises();
    const clearedPath = get(router.currentRoute).fullPath;
    expect(lastFetchedPayload().pnlReportScope).toBeUndefined();
    expect(lastFetchedPayload().offset).toBe(0);

    router.back();
    await flushPromises();
    expect(lastFetchedPayload()).toMatchObject({ offset: 10, pnlReportScope: true });
    expect(get(router.currentRoute).fullPath).toBe(scopedPath);

    router.forward();
    await flushPromises();
    expect(get(router.currentRoute).fullPath).toBe(clearedPath);
    expect(lastFetchedPayload().pnlReportScope).toBeUndefined();
    expect(lastFetchedPayload().offset).toBe(0);
  });

  it('should drop PnL scope and apply manualOnly=true atomically on selectConfirmed', async () => {
    const { list, router } = await mountPageListWithRealRouter(scopedUrl);

    list.selectConfirmed();
    await flushPromises();

    expect(get(router.currentRoute).query.manualOnly).toBe('true');
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.SCOPE]).toBeUndefined();
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.START]).toBeUndefined();
    expect(get(router.currentRoute).query[DataIssuesPnlScopeKeys.END]).toBeUndefined();

    const payload = lastFetchedPayload();
    expect(payload.manualOnly).toBe(true);
    expect(payload.pnlReportScope).toBeUndefined();
    expect(payload.state).toBeUndefined();
  });
});
