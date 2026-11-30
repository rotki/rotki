<script setup lang="ts">
import { RuiAlert, RuiButton, RuiIcon, RuiProgress, RuiTooltip } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, shallowRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { definePage } from 'vue-router/experimental';
import { msg } from '@/message-key';
import { NoteLocation } from '@/modules/core/common/notes';
import PnlBreakdownSection from '@/modules/history/pnl/components/PnlBreakdownSection.vue';
import PnlExportDialog from '@/modules/history/pnl/components/PnlExportDialog.vue';
import PnlHealthAlerts from '@/modules/history/pnl/components/PnlHealthAlerts.vue';
import PnlInsightsRow from '@/modules/history/pnl/components/PnlInsightsRow.vue';
import PnlKpiCards from '@/modules/history/pnl/components/PnlKpiCards.vue';
import PnlPeriodBar from '@/modules/history/pnl/components/PnlPeriodBar.vue';
import PnlRulesAndSettingsSection from '@/modules/history/pnl/components/PnlRulesAndSettingsSection.vue';
import { PnlExportFile } from '@/modules/history/pnl/types';
import { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import TablePageLayout from '@/modules/shell/layout/TablePageLayout.vue';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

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

const exportDialogOpen = shallowRef<boolean>(false);

const {
  error,
  filter,
  isInvalidCustomRange,
  loading,
  modelCustomEnd,
  modelCustomStart,
  modelQuarter,
  modelYear,
  processingFailure,
  processingState,
  processNow,
  reprocessCostBasis,
  summary,
  utcRangeLabel,
} = usePnlReport();

const isProcessing = computed<boolean>(() => get(processingState) === ProcessingState.RUNNING);

const exportDisabledReason = computed<string | null>(() => {
  if (get(isProcessing))
    return t('history.pnl.actions.export_disabled_processing');
  if (get(isInvalidCustomRange))
    return t('history.pnl.actions.export_disabled_invalid_range');
  if (get(loading))
    return t('history.pnl.actions.export_disabled_loading');
  if (get(error))
    return t('history.pnl.actions.export_disabled_error');
  const current = get(summary);
  if (current?.health.stale)
    return t('history.pnl.actions.export_disabled_stale');
  const hasExportableRows = current !== undefined
    && (current.totals.numEvents > 0 || current.exportCounts[PnlExportFile.ACQUISITIONS_AND_TRANSFERS] > 0);
  if (!hasExportableRows)
    return t('history.pnl.actions.export_disabled_empty');
  return null;
});

const isEmptyPeriod = computed<boolean>(() => {
  const current = get(summary);
  return !!current && !current.health.stale && current.totals.numEvents === 0;
});

const showReportSections = computed<boolean>(() => {
  const current = get(summary);
  return !!current && current.totals.numEvents > 0;
});

const activePeriodLabel = computed<string>(() => get(utcRangeLabel) ?? t('history.pnl.period.all_time_utc'));

function openExportDialog(): void {
  if (!get(exportDisabledReason))
    set(exportDialogOpen, true);
}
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

      <RuiTooltip
        :open-delay="200"
        :class-names="{ tooltip: 'max-w-64' }"
        data-testid="pnl-recalculate-tooltip"
      >
        <template #activator>
          <RuiButton
            variant="outlined"
            :loading="isProcessing"
            :disabled="isProcessing"
            data-testid="pnl-recalculate-button"
            @click="reprocessCostBasis()"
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
        {{ t('history.pnl.actions.recalculate_tooltip') }}
      </RuiTooltip>

      <RuiTooltip
        :disabled="!exportDisabledReason"
        :open-delay="200"
        :class-names="{ tooltip: 'max-w-64' }"
        data-testid="pnl-export-csv-tooltip"
      >
        <template #activator>
          <RuiButton
            color="primary"
            :disabled="!!exportDisabledReason"
            data-testid="pnl-export-csv-button"
            @click="openExportDialog()"
          >
            <template #prepend>
              <RuiIcon
                name="lu-file-down"
                size="16"
              />
            </template>
            {{ t('history.pnl.actions.export_csv') }}
          </RuiButton>
        </template>
        {{ exportDisabledReason }}
      </RuiTooltip>
    </template>

    <div class="flex flex-col gap-4">
      <PnlPeriodBar
        v-model:year="modelYear"
        v-model:quarter="modelQuarter"
        v-model:custom-start="modelCustomStart"
        v-model:custom-end="modelCustomEnd"
        :utc-range-label="utcRangeLabel"
        :method="summary?.method"
        :profit-currency="summary?.profitCurrency"
      />

      <RuiAlert
        v-if="error"
        type="error"
        data-testid="pnl-report-error"
      >
        {{ t('history.pnl.error', { message: error }) }}
      </RuiAlert>

      <div
        v-if="loading && !summary"
        class="flex items-center justify-center py-12"
        data-testid="pnl-report-loading"
      >
        <RuiProgress
          variant="indeterminate"
          circular
          color="primary"
        />
      </div>

      <RuiProgress
        v-if="loading && summary"
        variant="indeterminate"
        color="primary"
        data-testid="pnl-report-reloading"
      />

      <PnlHealthAlerts
        :health="error ? undefined : summary?.health"
        :num-unpriced-events="error ? 0 : (summary?.totals.numUnpricedEvents ?? 0)"
        :processing-state="processingState"
        :processing-failure="processingFailure"
        :from-timestamp="filter.fromTimestamp"
        :to-timestamp="filter.toTimestamp"
        @process-now="processNow()"
      />

      <template v-if="summary && !error">
        <div
          v-if="isEmptyPeriod"
          class="flex flex-col items-center justify-center gap-2 rounded-rui-card border border-rui-divider bg-rui-surface px-6 py-12 text-center"
          data-testid="pnl-empty-state"
        >
          <RuiIcon
            name="lu-file-spreadsheet"
            size="32"
            class="text-rui-text-secondary"
          />
          <h2 class="text-base font-semibold text-rui-text">
            {{ t('history.pnl.empty.title') }}
          </h2>
          <p class="max-w-md text-sm text-rui-text-secondary">
            {{ t('history.pnl.empty.description') }}
          </p>
        </div>

        <template v-else-if="showReportSections">
          <PnlKpiCards
            :totals="summary.totals"
            :profit-currency="summary.profitCurrency"
            :taxfree-after-period="summary.settings.taxfreeAfterPeriod"
          />

          <PnlInsightsRow
            :by-month="summary.breakdowns.byMonth"
            :insights="summary.insights"
            :totals="summary.totals"
            :profit-currency="summary.profitCurrency"
          />

          <PnlBreakdownSection
            :breakdowns="summary.breakdowns"
            :totals="summary.totals"
            :profit-currency="summary.profitCurrency"
            :from-timestamp="filter.fromTimestamp"
            :to-timestamp="filter.toTimestamp"
          />

          <PnlRulesAndSettingsSection
            :settings="summary.settings"
            :applied-rules="summary.appliedRules"
            :unruled-events-count="summary.unruledEventsCount"
            :profit-currency="summary.profitCurrency"
          />
        </template>

        <PnlExportDialog
          v-model="exportDialogOpen"
          :export-counts="summary.exportCounts"
          :profit-currency="summary.profitCurrency"
          :method="summary.method"
          :period-label="activePeriodLabel"
          :from-timestamp="filter.fromTimestamp"
          :to-timestamp="filter.toTimestamp"
        />
      </template>
    </div>
  </TablePageLayout>
</template>
