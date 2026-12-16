import type { SpamPrediction, SpamPredictionResponse, SpamPredictionToken } from '@/modules/assets/api/use-asset-spam-prediction-api';
import type { Collection } from '@/modules/core/common/collection';
import type { Filters } from '@/modules/history/data-issues/data-issue-filter-keys';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/core';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok, type Result } from 'plainfp/result';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ref } from 'vue';
import { RequestCancelled, type RequestError, RequestFailed } from '@/modules/core/api/request-result';
import { beginSession, endSession } from '@/modules/core/session/session-lifecycle';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import { PANEL_PAGE_SIZE } from '@/modules/history/data-issues/data-issues-panel-utils';
import { useDataIssuesPanelList } from '@/modules/history/data-issues/use-data-issues-panel-list';

const fetchData = vi.fn();
const { matchingAllowed } = await vi.hoisted(async () => {
  const { ref: refFn } = await import('vue');
  return { matchingAllowed: refFn<boolean>(false) };
});
const refreshSummary = vi.fn();
const refreshHealth = vi.fn();
const processNow = vi.fn();
const predictSpam = vi.fn<(tokens: SpamPredictionToken[]) => Promise<SpamPredictionResponse>>();

vi.mock(import('@/modules/assets/api/use-asset-spam-prediction-api'), async importOriginal => ({
  ...await importOriginal(),
  useAssetSpamPredictionApi: (): { predictSpam: typeof predictSpam } => ({ predictSpam }),
}));

vi.mock('@/modules/assets/spam/use-spam-token-trust', async () => ({
  useSpamTokenTrust: (await import('@test/utils/mocks/spam-token-trust')).createSpamTokenTrustMock().useSpamTokenTrust,
}));

vi.mock('@/modules/history/data-issues/use-data-issues', () => ({
  useDataIssues: (): Record<string, unknown> => ({ fetchData }),
}));

vi.mock('@/modules/premium/use-feature-access', () => ({
  PremiumFeature: { ASSET_MOVEMENT_MATCHING: 'asset_movement_matching' },
  useFeatureAccess: (): { allowed: typeof matchingAllowed } => ({ allowed: matchingAllowed }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-summary', () => ({
  useDataIssuesSummary: (): Record<string, unknown> => ({ refreshSummary }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-health', () => ({
  useDataIssuesHealth: (): Record<string, unknown> => ({
    healthError: ref(undefined),
    healthFailed: ref(false),
    isHealthCurrent: ref(true),
    isWaitingForProcessing: ref(false),
    processingStatus: ref({
      active: false,
      failed: false,
      hasCompletedFirstPass: true,
      notStarted: false,
      pendingDecodingCount: 0,
    }),
    processNow,
    refreshHealth,
  }),
}));

function createIssue(overrides: Partial<DataIssue> = {}): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: null,
    groupIdentifier: null,
    id: 1,
    kind: IssueKind.NEGATIVE_BALANCE,
    location: 'ethereum',
    locationLabel: '0x0000000000000000000000000000000000000001',
    payload: {},
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    tsEnd: 1710000000,
    tsStart: 1710000000,
    ...overrides,
  };
}

/** A page of `count` issues out of `found` total, with ids offset so pages differ. */
function collectionPage(count: number, found: number, startId = 1): Collection<DataIssue> {
  return {
    data: Array.from({ length: count }, (_, index) => createIssue({ id: startId + index })),
    found,
    limit: PANEL_PAGE_SIZE,
    total: found,
  };
}

/** The successful fetch of {@link collectionPage}. */
function page(count: number, found: number, startId = 1): Result<Collection<DataIssue>, RequestError> {
  return ok(collectionPage(count, found, startId));
}

describe('useDataIssuesPanelList', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    predictSpam.mockResolvedValue({});
    refreshSummary.mockResolvedValue(undefined);
    refreshHealth.mockResolvedValue(undefined);
    processNow.mockResolvedValue(undefined);
    set(matchingAllowed, false);
  });

  afterEach(() => {
    endSession();
  });

  it('should open the matching dialog from an unmatched transfer only with the premium feature', async () => {
    const transfer = createIssue({ eventIdentifier: 40, groupIdentifier: 'g-4', kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER });
    fetchData.mockResolvedValue(ok({ data: [transfer], found: 1, limit: PANEL_PAGE_SIZE, total: 1 }));
    const { refreshList, rows } = useDataIssuesPanelList(ref<Filters>({}));

    await refreshList();
    expect(get(rows)[0]?.eventRoute).toStrictEqual({
      name: '/history/events/',
      query: { asset: 'ETH', highlightedGroupIdentifier: 'g-4', targetGroupIdentifier: 'g-4' },
    });

    set(matchingAllowed, true);
    expect(get(rows)[0]?.eventRoute).toStrictEqual({
      name: '/history/events/',
      query: { openMatchAssetMovementsDialog: 'true' },
    });
  });

  it('should start empty before anything is loaded', () => {
    const { isEmpty, rows } = useDataIssuesPanelList(ref<Filters>({}));

    expect(get(rows)).toStrictEqual([]);
    expect(get(isEmpty)).toBe(true);
  });

  it('should replace the list on refresh', async () => {
    fetchData.mockResolvedValueOnce(page(2, 2));
    const { isEmpty, refreshList, rows } = useDataIssuesPanelList(ref<Filters>({}));

    await refreshList();

    expect(get(rows)).toHaveLength(2);
    expect(get(isEmpty)).toBe(false);
  });

  it('should request the current filters', async () => {
    const filters = ref<Filters>({ asset: 'BTC' });
    fetchData.mockResolvedValueOnce(page(1, 1));
    const { refreshList } = useDataIssuesPanelList(filters);

    await refreshList();

    expect(fetchData).toHaveBeenCalledWith(expect.objectContaining({ asset: 'BTC', offset: 0 }));
  });

  it('should read the filters at request time, not at construction', async () => {
    const filters = ref<Filters>({ asset: 'BTC' });
    fetchData.mockResolvedValue(page(1, 1));
    const { refreshList } = useDataIssuesPanelList(filters);

    set(filters, { asset: 'ETH' });
    await refreshList();

    expect(fetchData).toHaveBeenLastCalledWith(expect.objectContaining({ asset: 'ETH' }));
  });

  it('should append the next page and advance the offset', async () => {
    fetchData.mockResolvedValueOnce(page(PANEL_PAGE_SIZE, 40));
    const { loadMore, refreshList, rows } = useDataIssuesPanelList(ref<Filters>({}));
    await refreshList();

    fetchData.mockResolvedValueOnce(page(15, 40, 100));
    await loadMore();

    expect(fetchData).toHaveBeenLastCalledWith(expect.objectContaining({ offset: PANEL_PAGE_SIZE }));
    expect(get(rows)).toHaveLength(40);
  });

  it('should not fetch more once everything is loaded', async () => {
    fetchData.mockResolvedValueOnce(page(2, 2));
    const { loadMore, refreshList } = useDataIssuesPanelList(ref<Filters>({}));
    await refreshList();
    fetchData.mockClear();

    await loadMore();

    expect(fetchData).not.toHaveBeenCalled();
  });

  it('should reset the offset back to the first page on refresh', async () => {
    fetchData.mockResolvedValueOnce(page(PANEL_PAGE_SIZE, 40));
    const { loadMore, refreshList } = useDataIssuesPanelList(ref<Filters>({}));
    await refreshList();
    fetchData.mockResolvedValueOnce(page(15, 40, 100));
    await loadMore();

    fetchData.mockResolvedValueOnce(page(PANEL_PAGE_SIZE, 40));
    await refreshList();

    expect(fetchData).toHaveBeenLastCalledWith(expect.objectContaining({ offset: 0 }));
  });

  it('should ignore an overlapping loadMore so a scroll burst cannot double-fetch', async () => {
    fetchData.mockResolvedValueOnce(page(PANEL_PAGE_SIZE, 40));
    const { loadMore, refreshList } = useDataIssuesPanelList(ref<Filters>({}));
    await refreshList();

    fetchData.mockClear();
    fetchData.mockResolvedValue(page(15, 40, 100));
    await Promise.all([loadMore(), loadMore()]);

    expect(fetchData).toHaveBeenCalledOnce();
  });

  it('should expose the loading flag only while the first page is in flight', async () => {
    fetchData.mockResolvedValueOnce(page(1, 1));
    const { loading, refreshList } = useDataIssuesPanelList(ref<Filters>({}));

    const pending = refreshList();
    expect(get(loading)).toBe(true);
    await pending;

    expect(get(loading)).toBe(false);
  });

  it('should mark a page append with loadingMore, leaving loading untouched', async () => {
    fetchData.mockResolvedValueOnce(page(PANEL_PAGE_SIZE, 40));
    const { loading, loadingMore, loadMore, refreshList } = useDataIssuesPanelList(ref<Filters>({}));
    await refreshList();

    fetchData.mockResolvedValueOnce(page(15, 40, 100));
    const pending = loadMore();
    expect(get(loadingMore)).toBe(true);
    expect(get(loading)).toBe(false);
    await pending;

    expect(get(loadingMore)).toBe(false);
  });

  it('should expose a failed load and keep the rows it had', async () => {
    fetchData.mockResolvedValueOnce(page(2, 2));
    const { error, loading, refreshList, rows } = useDataIssuesPanelList(ref<Filters>({}));
    await refreshList();

    const failure = RequestFailed({ cause: new Error('boom'), message: 'boom' });
    fetchData.mockResolvedValueOnce(err(failure));
    await refreshList();

    expect(get(loading)).toBe(false);
    expect(get(error)).toBe(failure);
    expect(get(rows)).toHaveLength(2);
  });

  it('should clear the failure once a later load succeeds', async () => {
    fetchData.mockResolvedValueOnce(err(RequestFailed({ cause: new Error('boom'), message: 'boom' })));
    const { error, refreshList } = useDataIssuesPanelList(ref<Filters>({}));
    await refreshList();

    fetchData.mockResolvedValueOnce(page(1, 1));
    await refreshList();

    expect(get(error)).toBeUndefined();
  });

  it('should not report a cancelled load as a failure', async () => {
    fetchData.mockResolvedValueOnce(err(RequestCancelled({ message: 'Request was cancelled' })));
    const { error, refreshList } = useDataIssuesPanelList(ref<Filters>({}));

    await refreshList();

    expect(get(error)).toBeUndefined();
  });

  it('should report a remediating row so the caller can start polling', async () => {
    fetchData.mockResolvedValueOnce(ok({
      ...collectionPage(1, 1),
      data: [createIssue({ state: IssueState.AUTO_REMEDIATING })],
    }));
    const { hasRemediatingRows, refreshList } = useDataIssuesPanelList(ref<Filters>({}));

    await refreshList();

    expect(get(hasRemediatingRows)).toBe(true);
  });

  it('should report no remediating rows when every issue is settled', async () => {
    fetchData.mockResolvedValueOnce(ok({
      ...collectionPage(1, 1),
      data: [createIssue({ state: IssueState.OPEN })],
    }));
    const { hasRemediatingRows, refreshList } = useDataIssuesPanelList(ref<Filters>({}));

    await refreshList();

    expect(get(hasRemediatingRows)).toBe(false);
  });

  it('should describe each row so the card does not have to', async () => {
    fetchData.mockResolvedValueOnce(page(1, 1));
    const { refreshList, rows } = useDataIssuesPanelList(ref<Filters>({}));

    await refreshList();

    const [row] = get(rows);
    expect(row.issue.id).toBe(1);
    expect(row.description.messageKey).toBeTruthy();
  });

  it('should refresh the list, badge summary, and accounting health together', async () => {
    fetchData.mockResolvedValueOnce(page(1, 1));
    const { loadedOnce, reloadAll } = useDataIssuesPanelList(ref<Filters>({}));

    expect(get(loadedOnce)).toBe(false);
    await reloadAll();

    expect(fetchData).toHaveBeenCalledOnce();
    expect(refreshSummary).toHaveBeenCalledOnce();
    expect(refreshHealth).toHaveBeenCalledOnce();
    expect(get(loadedOnce)).toBe(true);
    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    expect(get(loadedOnce)).toBe(false);
    fetchData.mockResolvedValueOnce(page(0, 0));
    await reloadAll();
    expect(get(loadedOnce)).toBe(true);
  });

  it('should attach spam assessments to ERC-20 rows and omit them for non-ERC-20 rows', async () => {
    beginSession();
    const token = 'eip155:1/erc20:0x1111111111111111111111111111111111111111';
    const prediction: SpamPrediction = {
      flagged: true,
      modelReasons: [],
      observedSignals: [],
      spamProbability: 0.92,
      threshold: 0.5,
    };
    predictSpam.mockResolvedValueOnce({ [token]: prediction });
    fetchData.mockResolvedValueOnce(ok({
      ...collectionPage(2, 2),
      data: [createIssue({ asset: token, id: 1 }), createIssue({ asset: 'ETH', id: 2 })],
    }));

    const { refreshList, rows } = useDataIssuesPanelList(ref<Filters>({}));
    await refreshList();
    await flushPromises();

    expect(predictSpam).toHaveBeenCalledExactlyOnceWith([{ identifier: token }]);
    expect(get(rows)[0].spamAssessment).toStrictEqual({ prediction, status: 'ready' });
    expect(get(rows)[1].spamAssessment).toBeUndefined();
  });
});
