import { get } from '@vueuse/shared';
import { computed, type ComputedRef } from 'vue';
import { pnlFilterKey } from '@/modules/history/pnl/pnl-filters';
import { isStaleAfterPeriod } from '@/modules/history/pnl/pnl-period';
import { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import { usePnlReviewStore } from '@/modules/history/pnl/use-pnl-review-store';

interface PnlReportActions {
  confirmRecalculate: () => Promise<void>;
  hideReportContent: ComputedRef<boolean>;
  isEmptyPeriod: ComputedRef<boolean>;
  isPendingEmptyPeriod: ComputedRef<boolean>;
  isStaleEmptyPeriod: ComputedRef<boolean>;
  isStaleInPeriod: ComputedRef<boolean>;
  loadedPeriodKey: ComputedRef<string>;
  onPresetApplied: () => Promise<void>;
  onRuleSaved: () => Promise<void>;
  report: ReturnType<typeof usePnlReport>;
  reportPending: ComputedRef<boolean>;
  showReadiness: ComputedRef<boolean>;
  showReportSections: ComputedRef<boolean>;
  startReview: (ruleSaved: boolean) => void;
}

export function usePnlReportActions(): PnlReportActions {
  const report = usePnlReport();
  const reviewStore = usePnlReviewStore();

  const hideReportContent = computed<boolean>(() => Boolean(get(report.error)) || get(report.isInvalidCustomRange));

  const isStaleInPeriod = computed<boolean>(() => {
    const current = get(report.summary);
    return Boolean(current?.health.stale) && !isStaleAfterPeriod(current?.health.unprocessedFromTs, get(report.loadedFilter)?.toTimestamp);
  });

  const reportPending = computed<boolean>(() =>
    get(report.isSnapshotUpdating) || get(report.isProcessing) || get(report.hasProcessedSinceLoad));

  const showReadiness = computed<boolean>(() => {
    const current = get(report.summary);
    return !!current && !get(hideReportContent) && (
      get(isStaleInPeriod)
      || current.health.openDataIssues.total > 0
      || current.totals.numUnpricedEvents > 0
      || current.unruledEventsCount > 0
    );
  });

  const isEmptyPeriod = computed<boolean>(() => {
    const current = get(report.summary);
    return !!current && !get(isStaleInPeriod) && current.totals.numEvents === 0;
  });

  const isStaleEmptyPeriod = computed<boolean>(() => {
    const current = get(report.summary);
    return !!current && get(isStaleInPeriod) && current.totals.numEvents === 0 && !get(report.isProcessing) && !get(report.hasProcessedSinceLoad);
  });

  /** A running pass that has not reached this period yet, so nothing is known about it. */
  const isPendingEmptyPeriod = computed<boolean>(() => {
    const current = get(report.summary);
    return !!current && get(isStaleInPeriod) && current.totals.numEvents === 0 && get(report.isProcessing);
  });

  const showReportSections = computed<boolean>(() => {
    const current = get(report.summary);
    return !!current && current.totals.numEvents > 0;
  });

  const loadedPeriodKey = computed<string>(() => pnlFilterKey(get(report.loadedFilter)));

  function startReview(ruleSaved: boolean): void {
    const current = get(report.summary);
    if (!current || get(report.isSnapshotUpdating))
      return;
    reviewStore.startReview(current, {
      customEnd: get(report.modelCustomEnd),
      customStart: get(report.modelCustomStart),
      quarter: get(report.modelQuarter),
      year: get(report.modelYear),
    }, ruleSaved, get(report.loadedFilter));
  }

  /** A deferred or failed start still needs a fresh stale marker. */
  async function processChanges(): Promise<void> {
    if (!get(report.isProcessing))
      await report.processNow();
    if (!get(report.isProcessing))
      await report.refresh();
  }

  async function onRuleSaved(): Promise<void> {
    startReview(true);
    await processChanges();
  }

  async function confirmRecalculate(): Promise<void> {
    if (!get(report.isProcessing))
      await report.reprocessCostBasis();
  }

  return {
    confirmRecalculate,
    hideReportContent,
    isEmptyPeriod,
    isPendingEmptyPeriod,
    isStaleEmptyPeriod,
    isStaleInPeriod,
    loadedPeriodKey,
    onPresetApplied: processChanges,
    onRuleSaved,
    report,
    reportPending,
    showReadiness,
    showReportSections,
    startReview,
  };
}
