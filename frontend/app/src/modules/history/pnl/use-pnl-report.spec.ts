import type { LocationQuery, LocationQueryRaw } from 'vue-router';
import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { makePnlSummary } from '@test/fixtures/pnl-report';
import { withSetup } from '@test/utils/with-setup';
import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, reactive } from 'vue';
import { Currency } from '@/modules/assets/amount-display/currencies';
import { RequestCancelledError } from '@/modules/core/api/request-queue/errors';
import { ApiValidationError } from '@/modules/core/api/types/errors';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';
import { useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';
import { ALL_TIME_YEAR, CUSTOM_YEAR, CustomRangeError, formatUtcRangeLabel, getQuarterUtcBounds } from '@/modules/history/pnl/pnl-period';
import { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const { mockLocale } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return { mockLocale: ref<string>('') };
});

const fetchPnlSummary = vi.fn<(filter?: PnlSummaryFilter, signal?: AbortSignal) => Promise<PnlReportSummary>>();
const refreshSummary = vi.fn<() => Promise<void>>();
const triggerProcessing = vi.fn<() => Promise<boolean>>();
const triggerCostBasisReprocessing = vi.fn<() => Promise<boolean>>();
const mockRoute = reactive<{ query: LocationQuery }>({ query: {} });
const routerReplace = vi.fn<(location: { query?: LocationQueryRaw }) => Promise<void>>(async ({ query }) => {
  const next: LocationQuery = {};
  for (const [key, value] of Object.entries(query ?? {})) {
    if (typeof value === 'string' || value === null)
      next[key] = value;
    else if (typeof value === 'number')
      next[key] = String(value);
  }
  mockRoute.query = next;
});

vi.mock('vue-i18n', async () => {
  const { mockT } = await import('@test/i18n');
  return {
    useI18n: (): { locale: typeof mockLocale; t: typeof mockT; te: typeof mockT } => ({ locale: mockLocale, t: mockT, te: mockT }),
  };
});

vi.mock('vue-router', () => ({
  useRoute: (): typeof mockRoute => mockRoute,
  useRouter: (): { replace: typeof routerReplace } => ({ replace: routerReplace }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-summary', () => ({
  useDataIssuesSummary: (): { refreshSummary: typeof refreshSummary } => ({ refreshSummary }),
}));

vi.mock('@/modules/history/pnl/use-pnl-report-api', () => ({
  usePnlReportApi: (): { fetchPnlSummary: typeof fetchPnlSummary } => ({ fetchPnlSummary }),
}));

vi.mock('@/modules/history/balances/use-historical-balances', () => ({
  useHistoricalBalances: (): {
    triggerCostBasisReprocessing: typeof triggerCostBasisReprocessing;
    triggerHistoricalBalancesProcessing: typeof triggerProcessing;
  } => ({
    triggerCostBasisReprocessing,
    triggerHistoricalBalancesProcessing: triggerProcessing,
  }),
}));

describe('usePnlReport', () => {
  let unmount: (() => void) | undefined;

  function setup(initialYear = '2025'): ReturnType<typeof usePnlReport> {
    const { result, wrapper } = withSetup(() => usePnlReport(initialYear));
    unmount = (): void => {
      wrapper.unmount();
    };
    return result;
  }

  beforeEach(() => {
    setActivePinia(createPinia());
    set(mockLocale, '');
    unmount = undefined;
    mockRoute.query = {};
    routerReplace.mockClear();
    fetchPnlSummary.mockReset().mockResolvedValue(makePnlSummary());
    refreshSummary.mockReset().mockResolvedValue(undefined);
    triggerProcessing.mockReset().mockResolvedValue(true);
    triggerCostBasisReprocessing.mockReset().mockResolvedValue(true);
  });

  afterEach(() => {
    unmount?.();
    vi.useRealTimers();
  });

  it('should refresh a fixed period when history filters change and clear', async () => {
    mockRoute.query = { counterparties: 'gas', locationLabels: ['alice', 'bob'], year: '2025' };
    const report = setup();
    await flushPromises();
    const bounds = getQuarterUtcBounds(2025, Quarter.ALL);
    expect(get(report.loadedFilter)).toEqual({ ...bounds, counterparties: ['gas'], locationLabels: ['alice', 'bob'] });
    mockRoute.query = { asset: 'ETH', year: '2025' };
    await flushPromises();
    expect(get(report.loadedFilter)).toEqual({ ...bounds, asset: 'ETH' });
    mockRoute.query = { year: '2025' };
    await flushPromises();
    expect(get(report.loadedFilter)).toEqual(bounds);
    expect(fetchPnlSummary).toHaveBeenCalledTimes(3);
  });

  it('should fetch immediately for the initial year and refetch when period changes', async () => {
    const report = setup('2025');
    await flushPromises();

    expect(fetchPnlSummary).toHaveBeenCalledTimes(1);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(getQuarterUtcBounds(2025, Quarter.ALL), expect.any(AbortSignal));
    expect(get(report.summary)?.profitCurrency).toBe('USD');
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2025, Quarter.ALL));
    expect(get(report.loading)).toBe(false);

    set(report.modelQuarter, Quarter.Q2);
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(getQuarterUtcBounds(2025, Quarter.Q2), expect.any(AbortSignal));
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2025, Quarter.Q2));

    set(report.modelYear, ALL_TIME_YEAR);
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(3);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith({}, expect.any(AbortSignal));
    expect(get(report.loadedFilter)).toEqual({});
  });

  it('should restore period from route query on mount and persist updates via router.replace', async () => {
    mockRoute.query = { keep: '1', quarter: Quarter.Q3, year: '2024' };
    const report = setup('2025');
    await flushPromises();

    expect(get(report.modelYear)).toBe('2024');
    expect(get(report.modelQuarter)).toBe(Quarter.Q3);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(getQuarterUtcBounds(2024, Quarter.Q3), expect.any(AbortSignal));
    expect(routerReplace).not.toHaveBeenCalled();

    set(report.modelYear, CUSTOM_YEAR);
    set(report.modelCustomStart, 1700000000);
    set(report.modelCustomEnd, 1705000000);
    await flushPromises();

    expect(routerReplace).toHaveBeenLastCalledWith({
      query: { from: '1700000000', keep: '1', to: '1705000000', year: CUSTOM_YEAR },
    });
    unmount?.();

    const restored = setup('2025');
    await flushPromises();
    expect(get(restored.modelYear)).toBe(CUSTOM_YEAR);
    expect(get(restored.modelCustomStart)).toBe(1700000000);
    expect(get(restored.modelCustomEnd)).toBe(1705000000);
  });

  it('should reconcile external route.query changes after mount without looping or seeding open-ended custom', async () => {
    const report = setup('2025');
    await flushPromises();
    fetchPnlSummary.mockClear();
    routerReplace.mockClear();

    mockRoute.query = { quarter: Quarter.Q1, year: '2024' };
    await flushPromises();
    expect(get(report.modelYear)).toBe('2024');
    expect(get(report.modelQuarter)).toBe(Quarter.Q1);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(getQuarterUtcBounds(2024, Quarter.Q1), expect.any(AbortSignal));
    expect(routerReplace).not.toHaveBeenCalled();

    mockRoute.query = { year: CUSTOM_YEAR };
    await flushPromises();
    expect(get(report.modelYear)).toBe(CUSTOM_YEAR);
    expect(get(report.modelCustomStart)).toBeUndefined();
    expect(get(report.modelCustomEnd)).toBeUndefined();
    expect(fetchPnlSummary).toHaveBeenLastCalledWith({}, expect.any(AbortSignal));
    expect(routerReplace).not.toHaveBeenCalled();

    mockRoute.query = { from: '1700000000', to: '1705000000', year: CUSTOM_YEAR };
    await flushPromises();
    expect(get(report.modelCustomStart)).toBe(1700000000);
    expect(get(report.modelCustomEnd)).toBe(1705000000);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(
      { fromTimestamp: 1700000000, toTimestamp: 1705000000 },
      expect.any(AbortSignal),
    );
    expect(routerReplace).not.toHaveBeenCalled();

    mockRoute.query = {};
    await flushPromises();
    expect(get(report.modelYear)).toBe('2025');
    expect(get(report.modelQuarter)).toBe(Quarter.ALL);
    expect(get(report.modelCustomStart)).toBeUndefined();
    expect(get(report.modelCustomEnd)).toBeUndefined();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(4);
    expect(routerReplace).toHaveBeenCalledTimes(1);
    expect(routerReplace).toHaveBeenLastCalledWith({ query: { year: '2025' } });
  });

  it('should seed, clamp, and clear custom bounds across year transitions without redundant refetches', async () => {
    vi.useFakeTimers();
    const midMay2025 = new Date('2025-05-15T12:00:00Z');
    const nowSeconds = Math.floor(midMay2025.getTime() / 1000);
    vi.setSystemTime(midMay2025);

    const report = setup('2025');
    await flushPromises();

    // Active year clamps seeded end to now
    set(report.modelYear, CUSTOM_YEAR);
    await flushPromises();
    expect(get(report.modelCustomStart)).toBe(getQuarterUtcBounds(2025, Quarter.ALL).fromTimestamp);
    expect(get(report.modelCustomEnd)).toBe(nowSeconds);

    // Leaving Custom clears bounds; entering Custom from active Q2 clamps to now
    set(report.modelYear, '2025');
    set(report.modelQuarter, Quarter.Q2);
    await flushPromises();
    expect(get(report.modelCustomStart)).toBeUndefined();
    expect(get(report.modelCustomEnd)).toBeUndefined();

    set(report.modelYear, CUSTOM_YEAR);
    await flushPromises();
    expect(get(report.modelCustomStart)).toBe(getQuarterUtcBounds(2025, Quarter.Q2).fromTimestamp);
    expect(get(report.modelCustomEnd)).toBe(nowSeconds);

    // Completed period (2025 Q1) seeds exact bounds without triggering a refetch on enter or exit
    set(report.modelYear, '2025');
    set(report.modelQuarter, Quarter.Q1);
    await flushPromises();
    fetchPnlSummary.mockClear();

    const q1Bounds = getQuarterUtcBounds(2025, Quarter.Q1);
    set(report.modelYear, CUSTOM_YEAR);
    await flushPromises();
    expect(get(report.modelCustomStart)).toBe(q1Bounds.fromTimestamp);
    expect(get(report.modelCustomEnd)).toBe(q1Bounds.toTimestamp);
    expect(fetchPnlSummary).not.toHaveBeenCalled();

    set(report.modelYear, '2025');
    await flushPromises();
    expect(fetchPnlSummary).not.toHaveBeenCalled();

    // Past full year seeds unclamped bounds without refetch
    set(report.modelYear, '2024');
    set(report.modelQuarter, Quarter.ALL);
    await flushPromises();
    fetchPnlSummary.mockClear();

    set(report.modelYear, CUSTOM_YEAR);
    await flushPromises();
    expect(get(report.modelCustomStart)).toBe(getQuarterUtcBounds(2024, Quarter.ALL).fromTimestamp);
    expect(get(report.modelCustomEnd)).toBe(getQuarterUtcBounds(2024, Quarter.ALL).toTimestamp);
    expect(fetchPnlSummary).not.toHaveBeenCalled();
  });

  it('should reset an unreachable future quarter to All when switching from an older year to the current year', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2025-05-15T00:00:00Z'));

    const report = setup('2024');
    await flushPromises();
    set(report.modelQuarter, Quarter.Q4);
    await flushPromises();
    fetchPnlSummary.mockClear();

    set(report.modelYear, '2025');
    await flushPromises();

    expect(get(report.modelQuarter)).toBe(Quarter.ALL);
    expect(fetchPnlSummary).toHaveBeenCalledTimes(1);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(getQuarterUtcBounds(2025, Quarter.ALL), expect.any(AbortSignal));
  });

  it('should skip fetching and refresh when a custom range is inverted, equal, or has a future start with empty end', async () => {
    vi.useFakeTimers();
    const midMay2025 = new Date('2025-05-15T12:00:00Z');
    const nowSeconds = Math.floor(midMay2025.getTime() / 1000);
    vi.setSystemTime(midMay2025);

    const report = setup('2025');
    await flushPromises();
    fetchPnlSummary.mockClear();

    set(report.modelYear, CUSTOM_YEAR);
    set(report.modelCustomStart, 1740000000);
    set(report.modelCustomEnd, 1730000000);
    await flushPromises();
    expect(get(report.customRangeError)).toBe(CustomRangeError.INVERTED);
    expect(get(report.isInvalidCustomRange)).toBe(true);
    expect(fetchPnlSummary).not.toHaveBeenCalled();

    set(report.modelCustomEnd, 1740000000);
    await flushPromises();
    expect(get(report.customRangeError)).toBe(CustomRangeError.INVERTED);

    set(report.modelCustomStart, nowSeconds + 3600);
    set(report.modelCustomEnd, undefined);
    await flushPromises();
    expect(get(report.customRangeError)).toBe(CustomRangeError.START_IN_FUTURE);
    await report.refresh();
    expect(fetchPnlSummary).not.toHaveBeenCalled();

    set(report.modelCustomStart, 1740000000);
    set(report.modelCustomEnd, 1745000000);
    await flushPromises();
    expect(get(report.customRangeError)).toBeNull();
    expect(get(report.isInvalidCustomRange)).toBe(false);
    expect(fetchPnlSummary).toHaveBeenCalledWith(
      { fromTimestamp: 1740000000, toTimestamp: 1745000000 },
      expect.any(AbortSignal),
    );
  });

  it('should show the reason for conflicting filters without the API field names', async () => {
    const message = 'Validator indices cannot be combined with addresses.';
    fetchPnlSummary.mockRejectedValueOnce(new ApiValidationError(JSON.stringify({ validator_indices: [message] })));
    const report = setup('2025');
    await flushPromises();
    expect(get(report.error)).toBe(message);
  });

  it('should surface error messages when fetching fails and ignore request cancellations', async () => {
    fetchPnlSummary.mockRejectedValueOnce(new Error('Database busy'));
    const report = setup('2025');
    await flushPromises();

    expect(get(report.error)).toBe('Database busy');
    expect(get(report.loading)).toBe(false);

    fetchPnlSummary.mockRejectedValueOnce(new RequestCancelledError('Cancelled'));
    await report.refresh();
    await flushPromises();

    expect(get(report.error)).toBeUndefined();
    expect(get(report.loading)).toBe(false);
  });

  it('should discard a different period on external cancellation and retry the selected period', async () => {
    const report = setup('2023');
    await flushPromises();
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2023, Quarter.ALL));

    fetchPnlSummary.mockRejectedValueOnce(new RequestCancelledError());
    set(report.modelYear, '2025');
    await flushPromises();

    expect(get(report.summary)).toBeUndefined();
    expect(get(report.loadedFilter)).toBeUndefined();
    expect(get(report.loading)).toBe(false);
    expect(get(report.isSnapshotUpdating)).toBe(false);
    expect(get(report.error)).toBeUndefined();

    await report.refresh();
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(getQuarterUtcBounds(2025, Quarter.ALL), expect.any(AbortSignal));
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2025, Quarter.ALL));
  });

  it('should retain a current report on cancellation unless processing has invalidated it', async () => {
    const report = setup();
    await flushPromises();
    const summary = get(report.summary);
    expect(summary).toBeDefined();

    fetchPnlSummary.mockRejectedValueOnce(new RequestCancelledError());
    await report.refresh();
    expect(get(report.summary)).toBe(summary);
    expect(get(report.isSnapshotUpdating)).toBe(false);

    fetchPnlSummary.mockRejectedValueOnce(new RequestCancelledError());
    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await flushPromises();
    expect(get(report.summary)).toBeUndefined();
    expect(get(report.loading)).toBe(false);
  });

  it('should auto-reload on processing, data-issue updates, and currency changes, and delegate reprocessing', async () => {
    const staleSummary = makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: 1700000000000 },
    });
    const freshSummary = makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: false, unprocessedFromTs: null },
    });
    fetchPnlSummary
      .mockResolvedValueOnce(staleSummary)
      .mockResolvedValueOnce(freshSummary)
      .mockResolvedValueOnce(freshSummary)
      .mockResolvedValueOnce(freshSummary)
      .mockResolvedValueOnce(makePnlSummary({ profitCurrency: 'EUR' }));

    const report = setup('2025');
    await flushPromises();
    expect(get(report.summary)?.health.stale).toBe(true);
    expect(refreshSummary).not.toHaveBeenCalled();

    await report.reprocessCostBasis();
    expect(triggerCostBasisReprocessing).toHaveBeenCalledTimes(1);

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    expect(get(report.hasProcessedSinceLoad)).toBe(true);
    await nextTick();
    await flushPromises();
    expect(get(report.hasProcessedSinceLoad)).toBe(false);
    expect(fetchPnlSummary).toHaveBeenCalledTimes(2);
    expect(refreshSummary).toHaveBeenCalledTimes(1);
    expect(get(report.summary)?.health.stale).toBe(false);

    useDataIssueRemediationStore().notifyRemediationCompleted();
    await nextTick();
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(3);
    expect(refreshSummary).toHaveBeenCalledTimes(2);

    useDataIssuesInboxStore().notifyIssuesChanged();
    await nextTick();
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(4);
    expect(refreshSummary).toHaveBeenCalledTimes(3);

    const settingsRepo = useSettingsRepo();
    settingsRepo.general = { ...settingsRepo.general, mainCurrency: new Currency('Euro', 'EUR', '€') };
    await nextTick();
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(5);
    expect(refreshSummary).toHaveBeenCalledTimes(3);
    expect(get(report.summary)?.profitCurrency).toBe('EUR');
  });

  it('should reflect an already-running background processingPhase before any manual click', async () => {
    const processingStore = useHistoricalBalanceProcessingStore();
    processingStore.notifyHistoricalBalanceProcessingProgressed(HistoricalBalanceProcessingPhase.COST_BASIS);

    const report = setup('2025');
    await flushPromises();
    expect(get(report.processingState)).toBe(ProcessingState.RUNNING);

    processingStore.notifyHistoricalBalanceProcessingCompleted();
    await nextTick();
    await flushPromises();
    expect(get(report.processingState)).toBe(ProcessingState.DONE);
  });

  it('should abort an earlier in-flight request, mark the snapshot updating, and keep loadedFilter aligned with the displayed summary', async () => {
    let firstSignal: AbortSignal | undefined;
    let rejectFirst: (reason: Error) => void = () => {};
    let resolveSecond: (value: PnlReportSummary) => void = () => {};
    fetchPnlSummary
      .mockResolvedValueOnce(makePnlSummary({ profitCurrency: 'USD' }))
      .mockImplementationOnce(async (_filter, signal) => {
        firstSignal = signal;
        return new Promise((_resolve, reject) => {
          rejectFirst = reject;
        });
      })
      .mockImplementationOnce(async () => new Promise((resolve) => {
        resolveSecond = resolve;
      }));

    const report = setup('2025');
    await flushPromises();
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2025, Quarter.ALL));
    expect(get(report.isSnapshotUpdating)).toBe(false);

    set(report.modelYear, '2024');
    await nextTick();
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2025, Quarter.ALL));
    expect(get(report.isSnapshotUpdating)).toBe(true);

    set(report.modelYear, '2023');
    await nextTick();

    expect(firstSignal?.aborted).toBe(true);
    rejectFirst(new Error('Stale 2024 failure'));
    await flushPromises();
    expect(get(report.error)).toBeUndefined();
    expect(get(report.loading)).toBe(true);
    expect(get(report.isSnapshotUpdating)).toBe(true);
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2025, Quarter.ALL));

    resolveSecond(makePnlSummary({ profitCurrency: 'EUR' }));
    await flushPromises();

    expect(get(report.summary)?.profitCurrency).toBe('EUR');
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2023, Quarter.ALL));
    expect(get(report.isSnapshotUpdating)).toBe(false);
  });

  it('should clear the previous snapshot on fetch failure so retry does not resurrect stale period data', async () => {
    let resolveRetry: (value: PnlReportSummary) => void = () => {};
    fetchPnlSummary
      .mockResolvedValueOnce(makePnlSummary({ profitCurrency: 'USD' }))
      .mockRejectedValueOnce(new Error('Period query failed'))
      .mockImplementationOnce(async () => new Promise((resolve) => {
        resolveRetry = resolve;
      }));

    const report = setup('2023');
    await flushPromises();
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2023, Quarter.ALL));
    expect(get(report.summary)?.profitCurrency).toBe('USD');

    set(report.modelYear, '2025');
    await flushPromises();
    expect(get(report.error)).toBe('Period query failed');
    expect(get(report.summary)).toBeUndefined();
    expect(get(report.loadedFilter)).toBeUndefined();
    expect(get(report.isSnapshotUpdating)).toBe(false);

    const retryPromise = report.refresh();
    await nextTick();
    expect(get(report.loading)).toBe(true);
    expect(get(report.error)).toBeUndefined();
    expect(get(report.summary)).toBeUndefined();
    expect(get(report.isSnapshotUpdating)).toBe(false);

    resolveRetry(makePnlSummary({ profitCurrency: 'EUR' }));
    await retryPromise;
    expect(get(report.loading)).toBe(false);
    expect(get(report.summary)?.profitCurrency).toBe('EUR');
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2025, Quarter.ALL));
    expect(get(report.isSnapshotUpdating)).toBe(false);
  });

  it('should open the whole year when a year is selected from the chart', async () => {
    const report = setup('2025');
    set(report.modelQuarter, Quarter.Q2);
    report.selectYear('2024');
    await flushPromises();

    expect(get(report.modelQuarter)).toBe(Quarter.ALL);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(getQuarterUtcBounds(2024, Quarter.ALL), expect.any(AbortSignal));
  });

  it('should show the last report of a period at once on return, marked as updating until the fresh one arrives', async () => {
    const first = setup('2025');
    await flushPromises();
    expect(get(first.summary)).toBeDefined();
    unmount?.();

    fetchPnlSummary.mockReturnValueOnce(new Promise<PnlReportSummary>(() => {}));
    const second = setup('2025');
    await nextTick();

    expect(get(second.summary)).toEqual(makePnlSummary());
    expect(get(second.loading)).toBe(true);
    expect(get(second.isSnapshotUpdating)).toBe(true);
    expect(fetchPnlSummary).toHaveBeenCalledTimes(2);
  });

  it('should not bring back a report from before a processing pass', async () => {
    setup('2025');
    await flushPromises();
    unmount?.();

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    fetchPnlSummary.mockReturnValueOnce(new Promise<PnlReportSummary>(() => {}));
    const afterPass = setup('2025');
    await nextTick();
    expect(get(afterPass.summary)).toBeUndefined();
  });

  it('should not bring back a report in another currency', async () => {
    setup('2025');
    await flushPromises();
    unmount?.();

    const settingsRepo = useSettingsRepo();
    settingsRepo.general = { ...settingsRepo.general, mainCurrency: new Currency('Euro', 'EUR', '€') };
    fetchPnlSummary.mockReturnValueOnce(new Promise<PnlReportSummary>(() => {}));
    const inEuro = setup('2025');
    await nextTick();
    expect(get(inEuro.summary)).toBeUndefined();
  });

  it('should format utcRangeLabel using the active i18n locale', async () => {
    const report = setup('2025');
    await flushPromises();
    const bounds = getQuarterUtcBounds(2025, Quarter.ALL);

    expect(get(report.utcRangeLabel)).toBe(formatUtcRangeLabel(bounds.fromTimestamp, bounds.toTimestamp, 'en'));

    set(mockLocale, 'de');
    expect(get(report.utcRangeLabel)).toBe(formatUtcRangeLabel(bounds.fromTimestamp, bounds.toTimestamp, 'de'));
    expect(get(report.utcRangeLabel)).not.toBe('Jan 1, 2025 – Dec 31, 2025 · UTC');
  });
});
