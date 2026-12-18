import type { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef } from 'vue';
import { usePnlReviewStore } from '@/modules/history/pnl/use-pnl-review-store';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

interface PnlReportActions {
  confirmRecalculate: () => Promise<void>;
  isProcessing: ComputedRef<boolean>;
  onRuleSaved: () => Promise<void>;
  selectYear: (year: string) => void;
  startReview: (ruleSaved: boolean) => void;
}

export function usePnlReportActions(report: ReturnType<typeof usePnlReport>): PnlReportActions {
  const reviewStore = usePnlReviewStore();
  const isProcessing = computed<boolean>(() => get(report.processingState) === ProcessingState.RUNNING);

  function startReview(ruleSaved: boolean): void {
    const current = get(report.summary);
    if (!current || get(report.isSnapshotUpdating))
      return;
    reviewStore.startReview(current, {
      customEnd: get(report.modelCustomEnd),
      customStart: get(report.modelCustomStart),
      quarter: get(report.modelQuarter),
      year: get(report.modelYear),
    }, ruleSaved);
  }

  /** Rule saves invalidate affected history. A deferred or failed start still needs a fresh stale marker. */
  async function onRuleSaved(): Promise<void> {
    startReview(true);
    if (!get(isProcessing))
      await report.processNow();
    if (!get(isProcessing))
      await report.refresh();
  }

  function selectYear(selectedYear: string): void {
    set(report.modelQuarter, Quarter.ALL);
    set(report.modelYear, selectedYear);
  }

  async function confirmRecalculate(): Promise<void> {
    if (!get(isProcessing))
      await report.reprocessCostBasis();
  }

  return { confirmRecalculate, isProcessing, onRuleSaved, selectYear, startReview };
}
