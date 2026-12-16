<script setup lang="ts">
import { RuiAlert, RuiButton, RuiProgress } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { definePage } from 'vue-router/experimental';
import { msg } from '@/message-key';
import { NoteLocation } from '@/modules/core/common/notes';
import PnlBreakdownSection from '@/modules/history/pnl/components/PnlBreakdownSection.vue';
import PnlEmptyState from '@/modules/history/pnl/components/PnlEmptyState.vue';
import PnlHealthAlerts from '@/modules/history/pnl/components/PnlHealthAlerts.vue';
import PnlInsightsRow from '@/modules/history/pnl/components/PnlInsightsRow.vue';
import PnlKpiCards from '@/modules/history/pnl/components/PnlKpiCards.vue';
import PnlPeriodBar from '@/modules/history/pnl/components/PnlPeriodBar.vue';
import PnlReportActions from '@/modules/history/pnl/components/PnlReportActions.vue';
import PnlReportSkeleton from '@/modules/history/pnl/components/PnlReportSkeleton.vue';
import PnlRulesAndSettingsSection from '@/modules/history/pnl/components/PnlRulesAndSettingsSection.vue';
import PnlTransfersNote from '@/modules/history/pnl/components/PnlTransfersNote.vue';
import { isStaleAfterPeriod } from '@/modules/history/pnl/pnl-period';
import { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import TablePageLayout from '@/modules/shell/layout/TablePageLayout.vue';

definePage({
  meta: {
    canNavigateBack: true,
    nav: {
      drawer: 'history-pnl',
      icon: 'lu-file-spreadsheet',
      labelKey: msg.$t('navigation_menu.history_sub.pnl'),
      order: 30,
      parent: '/history/',
    },
    noteLocation: NoteLocation.HISTORY,
  },
});

const { t } = useI18n({ useScope: 'global' });

const {
  customRangeError,
  error,
  hasProcessedSinceLoad,
  isInvalidCustomRange,
  isProcessing,
  isSnapshotUpdating,
  loadedFilter,
  loading,
  modelCustomEnd,
  modelCustomStart,
  modelQuarter,
  modelYear,
  processingFailure,
  processingProgress,
  processingState,
  processNow,
  refresh,
  reprocessCostBasis,
  selectYear,
  summary,
  utcRangeLabel,
} = usePnlReport();

const hideReportContent = computed<boolean>(() => Boolean(get(error)) || get(isInvalidCustomRange));

const isStaleInPeriod = computed<boolean>(() => {
  const current = get(summary);
  return Boolean(current?.health.stale) && !isStaleAfterPeriod(current?.health.unprocessedFromTs, get(loadedFilter)?.toTimestamp);
});

const isEmptyPeriod = computed<boolean>(() => {
  const current = get(summary);
  return !!current && !get(isStaleInPeriod) && current.totals.numEvents === 0;
});

const isStaleEmptyPeriod = computed<boolean>(() => {
  const current = get(summary);
  return !!current && get(isStaleInPeriod) && current.totals.numEvents === 0 && !get(isProcessing) && !get(hasProcessedSinceLoad);
});

/** A running pass that has not reached this period yet, so nothing is known about it. */
const isPendingEmptyPeriod = computed<boolean>(() => {
  const current = get(summary);
  return !!current && get(isStaleInPeriod) && current.totals.numEvents === 0 && get(isProcessing);
});

const showReportSections = computed<boolean>(() => {
  const current = get(summary);
  return !!current && current.totals.numEvents > 0;
});

const loadedPeriodKey = computed<string>(() => {
  const filter = get(loadedFilter);
  return `${filter?.fromTimestamp ?? ''}:${filter?.toTimestamp ?? ''}`;
});

async function confirmRecalculate(): Promise<void> {
  if (get(isProcessing))
    return;
  await reprocessCostBasis();
}
</script>

<template>
  <TablePageLayout :title="[t('navigation_menu.history'), t('navigation_menu.history_sub.pnl')]">
    <template #buttons>
      <PnlReportActions
        :summary="hideReportContent ? undefined : summary"
        :filter="loadedFilter"
        :period-label="utcRangeLabel ?? t('history.pnl.period.all_time_utc')"
        :processing="isProcessing"
        :updating="isSnapshotUpdating"
        @recalculate="confirmRecalculate()"
      />
    </template>

    <div class="flex flex-col gap-4">
      <PnlPeriodBar
        v-model:year="modelYear"
        v-model:quarter="modelQuarter"
        v-model:custom-start="modelCustomStart"
        v-model:custom-end="modelCustomEnd"
        :custom-range-error="customRangeError"
        :utc-range-label="utcRangeLabel"
        :method="hideReportContent ? undefined : summary?.method"
        :profit-currency="hideReportContent ? undefined : summary?.profitCurrency"
      />

      <RuiAlert
        v-if="isInvalidCustomRange"
        type="warning"
        data-testid="pnl-invalid-range-alert"
      >
        {{ t('history.pnl.period.invalid_range') }}
      </RuiAlert>

      <RuiAlert
        v-else-if="error || (!loading && !summary)"
        :type="error ? 'error' : 'info'"
        :data-testid="error ? 'pnl-report-error' : 'pnl-report-interrupted'"
      >
        <div class="flex flex-wrap items-center justify-between gap-3">
          <span>{{ error ? t('history.pnl.error', { message: error }) : t('history.pnl.interrupted') }}</span>
          <RuiButton
            size="sm"
            variant="outlined"
            :loading="loading"
            :disabled="loading"
            data-testid="pnl-report-retry"
            @click="refresh()"
          >
            {{ t('common.actions.retry') }}
          </RuiButton>
        </div>
      </RuiAlert>

      <PnlReportSkeleton
        v-if="loading && !summary && !isInvalidCustomRange"
        data-testid="pnl-report-loading"
      />

      <div class="relative flex flex-col gap-4">
        <div
          v-if="loading && isSnapshotUpdating"
          class="pointer-events-none absolute inset-x-0 -top-2.5 z-10"
          role="status"
          :aria-label="t('history.pnl.updating')"
          data-testid="pnl-report-reloading"
        >
          <RuiProgress
            variant="indeterminate"
            color="primary"
          />
        </div>

        <PnlHealthAlerts
          :health="hideReportContent || hasProcessedSinceLoad ? undefined : summary?.health"
          :has-realized-events="!hideReportContent && showReportSections"
          :num-unpriced-events="hideReportContent ? 0 : (summary?.totals.numUnpricedEvents ?? 0)"
          :unruled-events-count="hideReportContent ? 0 : (summary?.unruledEventsCount ?? 0)"
          :processing-state="processingState"
          :processing-details="{ failure: processingFailure, progress: processingProgress }"
          :filter="loadedFilter"
          :updating="isSnapshotUpdating"
          @process-now="processNow()"
        />

        <div
          v-if="summary && !hideReportContent"
          class="flex flex-col gap-4 transition-opacity"
          :class="{ 'opacity-60 pointer-events-none select-none': isSnapshotUpdating }"
          :aria-busy="isSnapshotUpdating"
          :inert="isSnapshotUpdating"
          data-testid="pnl-report-content"
        >
          <PnlEmptyState
            v-if="isEmptyPeriod || isStaleEmptyPeriod || isPendingEmptyPeriod"
            :stale="isStaleEmptyPeriod"
            :processing="isPendingEmptyPeriod"
            :filter="loadedFilter"
            :unruled-events-count="summary.unruledEventsCount"
            :disabled="isSnapshotUpdating"
          />

          <template v-else-if="showReportSections">
            <PnlKpiCards
              :partial="isStaleInPeriod && isProcessing"
              :totals="summary.totals"
              :profit-currency="summary.profitCurrency"
              :taxfree-after-period="summary.settings.taxfreeAfterPeriod"
              :open-data-issues="summary.health.openDataIssues"
            />

            <PnlTransfersNote
              :applied-rules="summary.appliedRules"
              :disabled="isSnapshotUpdating"
              :filter="loadedFilter"
              :profit-currency="summary.profitCurrency"
              :total-pnl="summary.totals.totalPnl"
            />

            <PnlInsightsRow
              :by-month="summary.breakdowns.byMonth"
              :insights="summary.insights"
              :totals="summary.totals"
              :profit-currency="summary.profitCurrency"
              :from-timestamp="loadedFilter?.fromTimestamp"
              :to-timestamp="loadedFilter?.toTimestamp"
              @select-year="selectYear($event)"
            />

            <PnlBreakdownSection
              :breakdowns="summary.breakdowns"
              :disabled="isSnapshotUpdating"
              :totals="summary.totals"
              :profit-currency="summary.profitCurrency"
              :from-timestamp="loadedFilter?.fromTimestamp"
              :to-timestamp="loadedFilter?.toTimestamp"
            />
          </template>

          <PnlRulesAndSettingsSection
            :settings="summary.settings"
            :applied-rules="summary.appliedRules"
            :has-realized-events="showReportSections"
            :rules-attribution-complete="summary.rulesAttributionComplete"
            :unruled-events-count="summary.unruledEventsCount"
            :profit-currency="summary.profitCurrency"
            :period-key="loadedPeriodKey"
          />
        </div>
      </div>
    </div>
  </TablePageLayout>
</template>
