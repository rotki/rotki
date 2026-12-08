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
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { useDataIssueRemediationStore } from '@/modules/history/data-issues/use-data-issue-remediation-store';
import { useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';
import { ALL_TIME_YEAR, CUSTOM_YEAR, CustomRangeError, getQuarterUtcBounds } from '@/modules/history/pnl/pnl-period';
import { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const fetchPnlSummary = vi.fn<(filter?: PnlSummaryFilter, signal?: AbortSignal) => Promise<PnlReportSummary>>();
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

vi.mock('vue-router', () => ({
  useRoute: (): typeof mockRoute => mockRoute,
  useRouter: (): { replace: typeof routerReplace } => ({ replace: routerReplace }),
}));

vi.mock('@/modules/history/pnl/use-pnl-report-api', () => ({
  usePnlReportApi: (): { fetchPnlSummary: typeof fetchPnlSummary } => ({
    fetchPnlSummary,
  }),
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
    unmount = undefined;
    mockRoute.query = {};
    routerReplace.mockClear();
    fetchPnlSummary.mockReset().mockResolvedValue(makePnlSummary());
    triggerProcessing.mockReset().mockResolvedValue(true);
    triggerCostBasisReprocessing.mockReset().mockResolvedValue(true);
  });

  afterEach(() => {
    unmount?.();
    vi.useRealTimers();
  });

  it('should fetch immediately for the initial year and refetch when period changes', async () => {
    const report = setup('2025');
    await flushPromises();

    expect(fetchPnlSummary).toHaveBeenCalledTimes(1);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(
      getQuarterUtcBounds(2025, Quarter.ALL),
      expect.any(AbortSignal),
    );
    expect(get(report.summary)?.profitCurrency).toBe('USD');
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2025, Quarter.ALL));
    expect(get(report.loading)).toBe(false);

    set(report.modelQuarter, Quarter.Q2);
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(2);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(
      getQuarterUtcBounds(2025, Quarter.Q2),
      expect.any(AbortSignal),
    );
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2025, Quarter.Q2));

    set(report.modelYear, ALL_TIME_YEAR);
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(3);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith({}, expect.any(AbortSignal));
    expect(get(report.loadedFilter)).toEqual({});
  });

  it('should restore period from route query on mount and persist period updates via router.replace', async () => {
    mockRoute.query = { quarter: Quarter.Q3, keep: '1', year: '2024' };
    const report = setup('2025');
    await flushPromises();

    expect(get(report.modelYear)).toBe('2024');
    expect(get(report.modelQuarter)).toBe(Quarter.Q3);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(
      getQuarterUtcBounds(2024, Quarter.Q3),
      expect.any(AbortSignal),
    );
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

  it('should reconcile external route.query changes after mount and refetch without looping', async () => {
    const report = setup('2025');
    await flushPromises();
    fetchPnlSummary.mockClear();
    routerReplace.mockClear();

    mockRoute.query = { quarter: Quarter.Q1, year: '2024' };
    await flushPromises();

    expect(get(report.modelYear)).toBe('2024');
    expect(get(report.modelQuarter)).toBe(Quarter.Q1);
    expect(fetchPnlSummary).toHaveBeenCalledTimes(1);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(
      getQuarterUtcBounds(2024, Quarter.Q1),
      expect.any(AbortSignal),
    );
    expect(routerReplace).not.toHaveBeenCalled();

    mockRoute.query = { from: '1700000000', to: '1705000000', year: CUSTOM_YEAR };
    await flushPromises();

    expect(get(report.modelYear)).toBe(CUSTOM_YEAR);
    expect(get(report.modelCustomStart)).toBe(1700000000);
    expect(get(report.modelCustomEnd)).toBe(1705000000);
    expect(fetchPnlSummary).toHaveBeenCalledTimes(2);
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
    expect(fetchPnlSummary).toHaveBeenCalledTimes(3);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(
      getQuarterUtcBounds(2025, Quarter.ALL),
      expect.any(AbortSignal),
    );
    expect(routerReplace).toHaveBeenCalledTimes(1);
    expect(routerReplace).toHaveBeenLastCalledWith({ query: { year: '2025' } });
  });

  it('should not seed custom bounds or mutate the URL on external navigation to open-ended custom', async () => {
    mockRoute.query = { year: '2024' };
    const report = setup('2025');
    await flushPromises();
    fetchPnlSummary.mockClear();
    routerReplace.mockClear();

    mockRoute.query = { year: CUSTOM_YEAR };
    await flushPromises();

    expect(get(report.modelYear)).toBe(CUSTOM_YEAR);
    expect(get(report.modelCustomStart)).toBeUndefined();
    expect(get(report.modelCustomEnd)).toBeUndefined();
    expect(routerReplace).not.toHaveBeenCalled();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(1);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith({}, expect.any(AbortSignal));
  });

  it('should clear custom bounds when leaving Custom so re-entering from another year seeds the new year', async () => {
    vi.useFakeTimers();
    const midMay2025 = new Date('2025-05-15T12:00:00Z');
    const nowSeconds = Math.floor(midMay2025.getTime() / 1000);
    vi.setSystemTime(midMay2025);

    const report = setup('2025');
    await flushPromises();

    set(report.modelYear, CUSTOM_YEAR);
    await flushPromises();
    expect(get(report.modelCustomStart)).toBe(getQuarterUtcBounds(2025, Quarter.ALL).fromTimestamp);
    expect(get(report.modelCustomEnd)).toBe(nowSeconds);

    set(report.modelYear, '2024');
    await flushPromises();
    expect(get(report.modelCustomStart)).toBeUndefined();
    expect(get(report.modelCustomEnd)).toBeUndefined();

    set(report.modelYear, CUSTOM_YEAR);
    await flushPromises();
    expect(get(report.modelCustomStart)).toBe(getQuarterUtcBounds(2024, Quarter.ALL).fromTimestamp);
    expect(get(report.modelCustomEnd)).toBe(getQuarterUtcBounds(2024, Quarter.ALL).toTimestamp);
  });

  it('should seed custom bounds from the previous period without triggering a redundant refetch', async () => {
    const report = setup('2025');
    await flushPromises();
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
  });

  it('should clamp seeded custom end to now for current year and active quarter while leaving past years unclamped', async () => {
    vi.useFakeTimers();
    const midMay2025 = new Date('2025-05-15T12:00:00Z');
    const nowSeconds = Math.floor(midMay2025.getTime() / 1000);
    vi.setSystemTime(midMay2025);

    const currentYearReport = setup('2025');
    await flushPromises();
    set(currentYearReport.modelYear, CUSTOM_YEAR);
    await flushPromises();

    expect(get(currentYearReport.modelCustomStart)).toBe(getQuarterUtcBounds(2025, Quarter.ALL).fromTimestamp);
    expect(get(currentYearReport.modelCustomEnd)).toBe(nowSeconds);
    unmount?.();

    mockRoute.query = {};
    const activeQuarterReport = setup('2025');
    await flushPromises();
    set(activeQuarterReport.modelQuarter, Quarter.Q2);
    await flushPromises();
    set(activeQuarterReport.modelYear, CUSTOM_YEAR);
    await flushPromises();

    expect(get(activeQuarterReport.modelCustomStart)).toBe(getQuarterUtcBounds(2025, Quarter.Q2).fromTimestamp);
    expect(get(activeQuarterReport.modelCustomEnd)).toBe(nowSeconds);
    unmount?.();

    mockRoute.query = {};
    const pastYearReport = setup('2024');
    await flushPromises();
    fetchPnlSummary.mockClear();
    set(pastYearReport.modelYear, CUSTOM_YEAR);
    await flushPromises();

    expect(get(pastYearReport.modelCustomStart)).toBe(getQuarterUtcBounds(2024, Quarter.ALL).fromTimestamp);
    expect(get(pastYearReport.modelCustomEnd)).toBe(getQuarterUtcBounds(2024, Quarter.ALL).toTimestamp);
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
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(
      getQuarterUtcBounds(2025, Quarter.ALL),
      expect.any(AbortSignal),
    );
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
    expect(fetchPnlSummary).not.toHaveBeenCalled();

    set(report.modelCustomStart, nowSeconds + 3600);
    set(report.modelCustomEnd, undefined);
    await flushPromises();
    expect(get(report.customRangeError)).toBe(CustomRangeError.START_IN_FUTURE);
    expect(get(report.isInvalidCustomRange)).toBe(true);
    expect(fetchPnlSummary).not.toHaveBeenCalled();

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

  it('should refresh automatically on processing completion, data-issue updates, and main currency changes', async () => {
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

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await nextTick();
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(2);
    expect(get(report.summary)?.health.stale).toBe(false);

    useDataIssueRemediationStore().notifyRemediationCompleted();
    await nextTick();
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(3);

    useDataIssuesInboxStore().notifyIssuesChanged();
    await nextTick();
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(4);

    const settingsRepo = useSettingsRepo();
    settingsRepo.general = { ...settingsRepo.general, mainCurrency: new Currency('Euro', 'EUR', '€') };
    await nextTick();
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(5);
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

  it('should abort an earlier in-flight request and keep loadedFilter aligned with the displayed summary', async () => {
    let firstSignal: AbortSignal | undefined;
    let resolveFirst: (value: PnlReportSummary) => void = () => {};
    let resolveSecond: (value: PnlReportSummary) => void = () => {};
    fetchPnlSummary
      .mockResolvedValueOnce(makePnlSummary({ profitCurrency: 'USD' }))
      .mockImplementationOnce(async (_filter, signal) => {
        firstSignal = signal;
        return new Promise((resolve) => {
          resolveFirst = resolve;
        });
      })
      .mockImplementationOnce(async () => new Promise((resolve) => {
        resolveSecond = resolve;
      }));

    const report = setup('2025');
    await flushPromises();
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2025, Quarter.ALL));

    set(report.modelYear, '2024');
    await nextTick();
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2025, Quarter.ALL));

    set(report.modelYear, '2023');
    await nextTick();

    expect(firstSignal?.aborted).toBe(true);
    resolveFirst(makePnlSummary({ profitCurrency: 'GBP' }));
    resolveSecond(makePnlSummary({ profitCurrency: 'EUR' }));
    await flushPromises();

    expect(get(report.summary)?.profitCurrency).toBe('EUR');
    expect(get(report.loadedFilter)).toEqual(getQuarterUtcBounds(2023, Quarter.ALL));
  });

  it('should trigger cost basis reprocessing and reload summary when it completes', async () => {
    const report = setup('2025');
    await flushPromises();
    fetchPnlSummary.mockClear();

    await report.reprocessCostBasis();
    expect(triggerCostBasisReprocessing).toHaveBeenCalledTimes(1);

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await nextTick();
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(1);
  });
});
