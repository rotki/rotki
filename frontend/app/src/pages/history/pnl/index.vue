<script setup lang="ts">
import { RuiAlert, RuiButton, RuiIcon, RuiProgress } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, useTemplateRef } from 'vue';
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
import PnlReviewChanges from '@/modules/history/pnl/components/PnlReviewChanges.vue';
import PnlRulesAndSettingsSection from '@/modules/history/pnl/components/PnlRulesAndSettingsSection.vue';
import { isStaleAfterPeriod } from '@/modules/history/pnl/pnl-period';
import { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import { usePnlReportActions } from '@/modules/history/pnl/use-pnl-report-actions';
import ConfirmPopover from '@/modules/shell/components/ConfirmPopover.vue';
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

const healthAlerts = useTemplateRef<InstanceType<typeof PnlHealthAlerts>>('healthAlerts');
const report = usePnlReport();

const {
  customRangeError,
  error,
  hasProcessedSinceLoad,
  isInvalidCustomRange,
  isSnapshotUpdating,
  loadedFilter,
  loading,
  modelCustomEnd,
  modelCustomStart,
  modelQuarter,
  modelYear,
  processingFailure,
  processingState,
  processNow,
  refresh,
  summary,
  utcRangeLabel,
} = report;

const { confirmRecalculate, isProcessing, onRuleSaved, selectYear, startReview } = usePnlReportActions(report);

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

const showReportSections = computed<boolean>(() => {
  const current = get(summary);
  return !!current && current.totals.numEvents > 0;
});

const loadedPeriodKey = computed<string>(() => {
  const filter = get(loadedFilter);
  return `${filter?.fromTimestamp ?? ''}:${filter?.toTimestamp ?? ''}`;
});

const recalculateQuestion = computed<InstanceType<typeof ConfirmPopover>['$props']['question']>(() => ({
  confirmLabel: t('history.pnl.actions.recalculate'),
  message: t('history.pnl.actions.recalculate_confirm_message'),
  title: t('history.pnl.actions.recalculate_confirm_title'),
  tone: 'warning',
}));
</script>

<template>
  <TablePageLayout :title="[t('navigation_menu.history'), t('navigation_menu.history_sub.pnl')]">
    <template #buttons>
      <RouterLink
        #default="{ navigate }"
        :to="{ name: '/settings/accounting/' }"
        custom
      >
        <RuiButton
          variant="outlined"
          data-testid="pnl-accounting-settings-button"
          @click="navigate()"
        >
          <template #prepend>
            <RuiIcon
              name="lu-settings"
              size="16"
            />
          </template>
          {{ t('history.pnl.actions.accounting_settings') }}
        </RuiButton>
      </RouterLink>

      <ConfirmPopover
        :question="recalculateQuestion"
        @confirm="confirmRecalculate()"
      >
        <template #activator="{ attrs }">
          <RuiButton
            variant="outlined"
            :loading="isProcessing"
            :disabled="isProcessing"
            data-testid="pnl-recalculate-button"
            v-bind="attrs"
          >
            <template #prepend>
              <RuiIcon
                name="lu-refresh-cw"
                size="16"
              />
            </template>
            {{ t('history.pnl.actions.recalculate') }}
          </RuiButton>
        </template>
      </ConfirmPopover>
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

      <div
        v-if="loading && !summary && !isInvalidCustomRange"
        class="flex items-center justify-center py-12"
        data-testid="pnl-report-loading"
      >
        <RuiProgress
          variant="indeterminate"
          circular
          color="primary"
        />
      </div>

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
          :pending="isSnapshotUpdating || isProcessing || isStaleInPeriod || hasProcessedSinceLoad"
        />

        <PnlHealthAlerts
          ref="healthAlerts"
          :summary="hideReportContent || hasProcessedSinceLoad ? undefined : summary"
          :processing-state="processingState"
          :processing-failure="processingFailure"
          :filter="loadedFilter"
          :updating="isSnapshotUpdating"
          @process-now="processNow()"
          @review-issues="startReview(false)"
          @rule-saved="onRuleSaved()"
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
            v-if="isEmptyPeriod || isStaleEmptyPeriod"
            :stale="isStaleEmptyPeriod"
            :filter="loadedFilter"
            :unruled-events-count="summary.unruledEvents.length > 0 ? 0 : summary.unruledEventsCount"
            :disabled="isSnapshotUpdating"
          />

          <template v-else-if="showReportSections">
            <PnlKpiCards
              :totals="summary.totals"
              :profit-currency="summary.profitCurrency"
              :taxfree-after-period="summary.settings.taxfreeAfterPeriod"
              :open-data-issues="summary.health.openDataIssues"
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
            :disabled="isSnapshotUpdating"
            :has-realized-events="showReportSections"
            :rules-attribution-complete="summary.rulesAttributionComplete"
            :unruled-events-count="summary.unruledEventsCount"
            :can-review-unruled="summary.unruledEvents.length > 0 && !isProcessing && !hasProcessedSinceLoad"
            :period-key="loadedPeriodKey"
            @review-unruled="healthAlerts?.reviewUnruled()"
          />
        </div>
      </div>
    </div>
  </TablePageLayout>
</template>
