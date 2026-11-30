import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { BigNumber, Zero } from '@rotki/common';
import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { type EffectScope, effectScope, nextTick } from 'vue';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { ALL_TIME_YEAR, CUSTOM_YEAR, getQuarterUtcBounds } from '@/modules/history/pnl/pnl-period';
import { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

const fetchPnlSummary = vi.fn<(filter?: PnlSummaryFilter, signal?: AbortSignal) => Promise<PnlReportSummary>>();
const triggerProcessing = vi.fn<() => Promise<boolean>>();

vi.mock('@/modules/history/pnl/use-pnl-report-api', () => ({
  usePnlReportApi: (): { fetchPnlSummary: typeof fetchPnlSummary } => ({
    fetchPnlSummary,
  }),
}));

vi.mock('@/modules/history/balances/use-historical-balances', () => ({
  useHistoricalBalances: (): { triggerHistoricalBalancesProcessing: typeof triggerProcessing } => ({
    triggerHistoricalBalancesProcessing: triggerProcessing,
  }),
}));

function makeSummary(overrides: Partial<PnlReportSummary> = {}): PnlReportSummary {
  return {
    appliedRules: [],
    breakdowns: { byAsset: [], byCategory: [], byLocation: [], byMonth: [] },
    exportCounts: {
      acquisitions_and_transfers: 0,
      lot_disposals: 0,
      pnl_events: 0,
      rules_and_settings: 0,
      summary: 0,
    },
    health: {
      openDataIssues: { byKind: {}, total: 0 },
      stale: false,
      unprocessedFromTs: null,
    },
    insights: { deductibleFees: Zero, largestLoss: null, topGainer: null },
    method: CostBasisMethod.FIFO,
    profitCurrency: 'USD',
    settings: {
      costBasisMethod: CostBasisMethod.FIFO,
      ethStakingTaxableAfterWithdrawalEnabled: false,
      includeCrypto2crypto: true,
      includeFeesInCostBasis: true,
      includeGasCosts: true,
      mainCurrency: 'USD',
      taxfreeAfterPeriod: null,
      treatEth2AsEth: false,
    },
    totals: {
      basisRemoved: Zero,
      disposalsTaxablePnl: BigNumber('100'),
      feesTaxablePnl: Zero,
      incomeTaxablePnl: Zero,
      lotsConsumedCount: 1,
      numEvents: 1,
      numUnpricedEvents: 0,
      proceeds: BigNumber('100'),
      taxablePnl: BigNumber('100'),
      taxfreeLotsCount: 0,
      taxfreePnl: Zero,
      totalPnl: BigNumber('100'),
    },
    unruledEventsCount: 0,
    ...overrides,
  };
}

describe('usePnlReport', () => {
  let scope: EffectScope;

  function setup(initialYear = '2025'): ReturnType<typeof usePnlReport> {
    const result = scope.run(() => usePnlReport(initialYear));
    if (!result)
      throw new Error('effectScope did not run');
    return result;
  }

  beforeEach(() => {
    setActivePinia(createPinia());
    scope = effectScope();
    fetchPnlSummary.mockReset().mockResolvedValue(makeSummary());
    triggerProcessing.mockReset().mockResolvedValue(true);
  });

  afterEach(() => {
    scope.stop();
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

  it('should skip fetching when a custom range has start after end', async () => {
    const report = setup('2025');
    await flushPromises();
    fetchPnlSummary.mockClear();

    set(report.modelYear, CUSTOM_YEAR);
    set(report.modelCustomStart, 1750000000);
    set(report.modelCustomEnd, 1740000000);
    await flushPromises();

    expect(get(report.isInvalidCustomRange)).toBe(true);
    expect(fetchPnlSummary).not.toHaveBeenCalled();

    set(report.modelCustomEnd, 1760000000);
    await flushPromises();
    expect(get(report.isInvalidCustomRange)).toBe(false);
    expect(fetchPnlSummary).toHaveBeenCalledWith(
      { fromTimestamp: 1750000000, toTimestamp: 1760000000 },
      expect.any(AbortSignal),
    );
  });

  it('should surface error messages when fetching fails', async () => {
    fetchPnlSummary.mockRejectedValueOnce(new Error('Database busy'));
    const report = setup('2025');
    await flushPromises();

    expect(get(report.error)).toBe('Database busy');
    expect(get(report.loading)).toBe(false);
  });

  it('should automatically refresh when historical balance processing completes', async () => {
    const staleSummary = makeSummary({
      health: { openDataIssues: { byKind: {}, total: 0 }, stale: true, unprocessedFromTs: 1700000000000 },
    });
    const freshSummary = makeSummary({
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
      .mockResolvedValueOnce(makeSummary({ profitCurrency: 'EUR' }));

    const report = setup('2025');
    await nextTick();

    set(report.modelYear, '2024');
    await flushPromises();

    expect(firstSignal?.aborted).toBe(true);
    resolveFirst(makeSummary({ profitCurrency: 'GBP' }));
    await flushPromises();

    expect(get(report.summary)?.profitCurrency).toBe('EUR');
  });
});
