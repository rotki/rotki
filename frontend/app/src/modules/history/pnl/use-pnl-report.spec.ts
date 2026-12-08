import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { makePnlSummary } from '@test/fixtures/pnl-report';
import { withSetup } from '@test/utils/with-setup';
import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import { RequestCancelledError } from '@/modules/core/api/request-queue/errors';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { ALL_TIME_YEAR, CUSTOM_YEAR, getQuarterUtcBounds } from '@/modules/history/pnl/pnl-period';
import { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import { Quarter } from '@/modules/settings/types/frontend-settings';

const fetchPnlSummary = vi.fn<(filter?: PnlSummaryFilter, signal?: AbortSignal) => Promise<PnlReportSummary>>();
const triggerProcessing = vi.fn<() => Promise<boolean>>();
const triggerCostBasisReprocessing = vi.fn<() => Promise<boolean>>();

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
    expect(get(report.loading)).toBe(false);

    set(report.modelQuarter, Quarter.Q2);
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(2);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith(
      getQuarterUtcBounds(2025, Quarter.Q2),
      expect.any(AbortSignal),
    );

    set(report.modelYear, ALL_TIME_YEAR);
    await flushPromises();
    expect(fetchPnlSummary).toHaveBeenCalledTimes(3);
    expect(fetchPnlSummary).toHaveBeenLastCalledWith({}, expect.any(AbortSignal));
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

    const activeQuarterReport = setup('2025');
    await flushPromises();
    set(activeQuarterReport.modelQuarter, Quarter.Q2);
    await flushPromises();
    set(activeQuarterReport.modelYear, CUSTOM_YEAR);
    await flushPromises();

    expect(get(activeQuarterReport.modelCustomStart)).toBe(getQuarterUtcBounds(2025, Quarter.Q2).fromTimestamp);
    expect(get(activeQuarterReport.modelCustomEnd)).toBe(nowSeconds);
    unmount?.();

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

  it('should skip fetching and refresh when a custom range has start after end', async () => {
    const report = setup('2025');
    await flushPromises();
    fetchPnlSummary.mockClear();

    set(report.modelYear, CUSTOM_YEAR);
    set(report.modelCustomStart, 1750000000);
    set(report.modelCustomEnd, 1740000000);
    await flushPromises();

    expect(get(report.isInvalidCustomRange)).toBe(true);
    expect(fetchPnlSummary).not.toHaveBeenCalled();

    await report.refresh();
    expect(fetchPnlSummary).not.toHaveBeenCalled();

    set(report.modelCustomEnd, 1760000000);
    await flushPromises();
    expect(get(report.isInvalidCustomRange)).toBe(false);
    expect(fetchPnlSummary).toHaveBeenCalledWith(
      { fromTimestamp: 1750000000, toTimestamp: 1760000000 },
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

  it('should automatically refresh when historical balance processing completes', async () => {
    const staleSummary = makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: 1700000000000 },
    });
    const freshSummary = makePnlSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: false, unprocessedFromTs: null },
    });
    fetchPnlSummary.mockResolvedValueOnce(staleSummary).mockResolvedValueOnce(freshSummary);

    const report = setup('2025');
    await flushPromises();
    expect(get(report.summary)?.health.stale).toBe(true);

    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await nextTick();
    await flushPromises();

    expect(fetchPnlSummary).toHaveBeenCalledTimes(2);
    expect(get(report.summary)?.health.stale).toBe(false);
  });

  it('should abort an earlier in-flight request when the user switches period', async () => {
    let firstSignal: AbortSignal | undefined;
    let resolveFirst: (value: PnlReportSummary) => void = () => {};
    fetchPnlSummary
      .mockImplementationOnce(async (_filter, signal) => {
        firstSignal = signal;
        return new Promise((resolve) => {
          resolveFirst = resolve;
        });
      })
      .mockResolvedValueOnce(makePnlSummary({ profitCurrency: 'EUR' }));

    const report = setup('2025');
    await nextTick();

    set(report.modelYear, '2024');
    await flushPromises();

    expect(firstSignal?.aborted).toBe(true);
    resolveFirst(makePnlSummary({ profitCurrency: 'GBP' }));
    await flushPromises();

    expect(get(report.summary)?.profitCurrency).toBe('EUR');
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
