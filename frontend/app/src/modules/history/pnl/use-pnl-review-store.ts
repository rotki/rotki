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
    const filter = resolvePeriodFilter(year, quarter, customStart, customEnd);
    const current = reviewForPeriod(filter);
    if (ruleSaved && current) {
      if (!current.ruleSaved)
        set(review, { ...current, ruleSaved: true });
      return;
    }

    set(review, {
      currency: summary.profitCurrency,
      filter,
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

  function reviewForPeriod(filter: PnlSummaryFilter): PnlReview | undefined {
    const current = get(review);
    return current?.filter.fromTimestamp === filter.fromTimestamp && current?.filter.toTimestamp === filter.toTimestamp
      ? current
      : undefined;
  }

  function getReturnQuery(filter: PnlSummaryFilter): Record<string, string> | undefined {
    const current = reviewForPeriod(filter);
    return current && serializePeriodQuery(current.period);
  }

  function dismiss(): void {
    set(review, undefined);
  }

  return { dismiss, getReturnQuery, review, startReview };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(usePnlReviewStore, import.meta.hot));
