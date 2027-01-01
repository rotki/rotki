<script setup lang="ts">
import { RuiAlert, RuiButton, RuiProgress } from '@rotki/ui-library';
import { useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { definePage } from 'vue-router/experimental';
import { msg } from '@/message-key';
import { NoteLocation } from '@/modules/core/common/notes';
import AccountingAssistant from '@/modules/history/data-issues/components/AccountingAssistant.vue';
import PnlBreakdownSection from '@/modules/history/pnl/components/PnlBreakdownSection.vue';
import PnlCostBasisSection from '@/modules/history/pnl/components/PnlCostBasisSection.vue';
import PnlEmptyState from '@/modules/history/pnl/components/PnlEmptyState.vue';
import PnlHealthAlerts from '@/modules/history/pnl/components/PnlHealthAlerts.vue';
import PnlInsightsRow from '@/modules/history/pnl/components/PnlInsightsRow.vue';
import PnlKpiCards from '@/modules/history/pnl/components/PnlKpiCards.vue';
import PnlPeriodBar from '@/modules/history/pnl/components/PnlPeriodBar.vue';
import PnlReportActions from '@/modules/history/pnl/components/PnlReportActions.vue';
import PnlReportSkeleton from '@/modules/history/pnl/components/PnlReportSkeleton.vue';
import PnlReviewChanges from '@/modules/history/pnl/components/PnlReviewChanges.vue';
import PnlRulesAndSettingsSection from '@/modules/history/pnl/components/PnlRulesAndSettingsSection.vue';
import { usePnlReportActions } from '@/modules/history/pnl/use-pnl-report-actions';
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
    noteLocation: NoteLocation.PROFIT_LOSS_REPORTS,
  },
});

const { t } = useI18n({ useScope: 'global' });

const healthAlerts = useTemplateRef<InstanceType<typeof PnlHealthAlerts>>('healthAlerts');

const {
  confirmRecalculate,
  hideReportContent,
  isEmptyPeriod,
  isPendingEmptyPeriod,
  isStaleEmptyPeriod,
  isStaleInPeriod,
  loadedPeriodKey,
  onPresetApplied,
  onRuleSaved,
  report,
  reportPending,
  showReadiness,
  showReportSections,
  startReview,
} = usePnlReportActions();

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
  selectYear,
  summary,
  utcRangeLabel,
} = report;
</script>

<template>
  <TablePageLayout :title="[t('navigation_menu.history'), t('navigation_menu.history_sub.pnl')]">
    <template #buttons>
      <PnlReportActions
        :summary="hideReportContent ? undefined : summary"
        :filter="loadedFilter"
        :processing="isProcessing"
        :updating="isSnapshotUpdating"
        @preset-applied="onPresetApplied()"
        @recalculate="confirmRecalculate()"
      />
    </template>

    <div class="flex flex-col gap-4">
      <PnlPeriodBar
        v-model:year="modelYear"
        v-model:quarter="modelQuarter"
        v-model:custom-start="modelCustomStart"
        v-model:custom-end="modelCustomEnd"
        :filter="loadedFilter"
        :spending="hideReportContent || isStaleInPeriod ? undefined : summary?.spending"
        :updating="isSnapshotUpdating"
        :custom-range-error="customRangeError"
        :utc-range-label="utcRangeLabel"
        :method="hideReportContent ? undefined : summary?.method"
        :wallet-based="hideReportContent ? undefined : summary?.settings.walletBasedCostTracking"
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

        <PnlReviewChanges
          v-if="summary && loadedFilter && !hideReportContent"
          :filter="loadedFilter"
          :summary="summary"
          :pending="reportPending || isStaleInPeriod"
        />

        <PnlHealthAlerts
          ref="healthAlerts"
          :summary="hideReportContent || hasProcessedSinceLoad ? undefined : summary"
          :processing-state="processingState"
          :processing-details="{ failure: processingFailure, progress: processingProgress }"
          :filter="loadedFilter"
          :updating="isSnapshotUpdating"
          @process-now="processNow()"
          @review-issues="startReview(false)"
          @rule-saved="onRuleSaved()"
        />

        <AccountingAssistant
          v-if="loadedFilter && showReadiness"
          :busy="reportPending"
          :context="{ report: 'readiness', filter: loadedFilter }"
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
            :unruled-events-count="summary.unruledEventGroups.length > 0 ? 0 : summary.unruledEventsCount"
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

            <PnlCostBasisSection
              :key="loadedPeriodKey"
              :summary="summary"
              :disabled="reportPending || isStaleInPeriod"
              :filter="loadedFilter"
            />

            <PnlInsightsRow
              :by-month="summary.breakdowns.byMonth"
              :insights="summary.insights"
              :totals="summary.totals"
              :profit-currency="summary.profitCurrency"
              :filter="loadedFilter"
              :from-timestamp="loadedFilter?.fromTimestamp"
              :to-timestamp="loadedFilter?.toTimestamp"
              @select-year="selectYear($event)"
            />

            <AccountingAssistant
              v-if="loadedFilter"
              :busy="reportPending && !isSnapshotUpdating"
              :context="{ report: 'drivers', filter: loadedFilter }"
            />

            <PnlBreakdownSection
              :breakdowns="summary.breakdowns"
              :disabled="isSnapshotUpdating"
              :totals="summary.totals"
              :profit-currency="summary.profitCurrency"
              :filter="loadedFilter"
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
            :can-review-unruled="summary.unruledEventGroups.length > 0 && !isProcessing && !hasProcessedSinceLoad"
            :period-key="loadedPeriodKey"
            @review-unruled="healthAlerts?.reviewUnruled()"
          />
        </div>
      </div>
    </div>
  </TablePageLayout>
</template>
