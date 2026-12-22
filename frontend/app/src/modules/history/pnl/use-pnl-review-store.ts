import type { BigNumber } from '@rotki/common';
import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { get, set } from '@vueuse/shared';
import { acceptHMRUpdate, defineStore } from 'pinia';
import { shallowRef } from 'vue';
import { type PnlPeriodState, resolvePeriodFilter, serializePeriodQuery } from '@/modules/history/pnl/pnl-period';

interface PnlReview {
  currency: string;
  filter: PnlSummaryFilter;
  incomplete: boolean;
  method: PnlReportSummary['method'];
  openIssues: number;
  period: PnlPeriodState;
  priceIssues: number;
  ruleSaved: boolean;
  total: BigNumber;
  unpriced: number;
  unruled: number;
}

/** Keep only the figures needed for a single review. Amounts must never travel in a route query. */
export const usePnlReviewStore = defineStore('history/pnl-review', () => {
  const review = shallowRef<PnlReview>();

  function startReview(summary: PnlReportSummary, period: PnlPeriodState, ruleSaved: boolean): void {
    const { customEnd, customStart, quarter, year } = period;
    set(review, {
      currency: summary.profitCurrency,
      filter: resolvePeriodFilter(year, quarter, customStart, customEnd),
      incomplete: !summary.rulesAttributionComplete,
      method: summary.method,
      openIssues: summary.health.openDataIssues.total,
      period,
      priceIssues: summary.health.openDataIssues.byKind.missing_price ?? 0,
      ruleSaved,
      total: summary.totals.totalPnl,
      unpriced: summary.totals.numUnpricedEvents,
      unruled: summary.unruledEventsCount,
    });
  }

  function getReturnQuery(filter: PnlSummaryFilter): Record<string, string> | undefined {
    const current = get(review);
    if (current && current.filter.fromTimestamp === filter.fromTimestamp && current.filter.toTimestamp === filter.toTimestamp)
      return serializePeriodQuery(current.period);
    return undefined;
  }

  function dismiss(): void {
    set(review, undefined);
  }

  return { dismiss, getReturnQuery, review, startReview };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(usePnlReviewStore, import.meta.hot));
