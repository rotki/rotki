<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import { RuiAlert, RuiButton, RuiIcon, RuiProgress, RuiTooltip } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import { definePage } from 'vue-router/experimental';
import { msg } from '@/message-key';
import { NoteLocation } from '@/modules/core/common/notes';
import { buildCostBasisEventsRoute } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import PnlBreakdownSection from '@/modules/history/pnl/components/PnlBreakdownSection.vue';
import PnlHealthAlerts from '@/modules/history/pnl/components/PnlHealthAlerts.vue';
import PnlInsightsRow from '@/modules/history/pnl/components/PnlInsightsRow.vue';
import PnlKpiCards from '@/modules/history/pnl/components/PnlKpiCards.vue';
import PnlPeriodBar from '@/modules/history/pnl/components/PnlPeriodBar.vue';
import PnlRulesAndSettingsSection from '@/modules/history/pnl/components/PnlRulesAndSettingsSection.vue';
import { usePnlReport } from '@/modules/history/pnl/use-pnl-report';
import ConfirmDialog from '@/modules/shell/components/dialogs/ConfirmDialog.vue';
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

const showRecalculateConfirm = ref<boolean>(false);

const {
  customRangeError,
  error,
  isInvalidCustomRange,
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
  reprocessCostBasis,
  summary,
  utcRangeLabel,
} = usePnlReport();

const isProcessing = computed<boolean>(() => get(processingState) === ProcessingState.RUNNING);

const hideReportContent = computed<boolean>(() => Boolean(get(error)) || get(isInvalidCustomRange));

const isEmptyPeriod = computed<boolean>(() => {
  const current = get(summary);
  return !!current && !current.health.stale && current.totals.numEvents === 0;
});

const showReportSections = computed<boolean>(() => {
  const current = get(summary);
  return !!current && current.totals.numEvents > 0;
});

const showRulesAndSettings = computed<boolean>(() => get(isEmptyPeriod) || get(showReportSections));

const emptyEventsRoute = computed<RouteLocationRaw>(() =>
  buildCostBasisEventsRoute({
    fromTimestamp: get(loadedFilter)?.fromTimestamp,
    toTimestamp: get(loadedFilter)?.toTimestamp,
  }));

function openRecalculateConfirm(): void {
  set(showRecalculateConfirm, true);
}

function closeRecalculateConfirm(): void {
  set(showRecalculateConfirm, false);
}

async function confirmRecalculate(): Promise<void> {
  if (get(isProcessing))
    return;
  set(showRecalculateConfirm, false);
  await reprocessCostBasis();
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
            @click="openRecalculateConfirm()"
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
    </template>

    <div class="flex flex-col gap-4">
      <PnlPeriodBar
        v-model:year="modelYear"
        v-model:quarter="modelQuarter"
        v-model:custom-start="modelCustomStart"
        v-model:custom-end="modelCustomEnd"
        :custom-range-error="customRangeError"
        :disabled="isProcessing"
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
        v-if="error && !isInvalidCustomRange"
        type="error"
        data-testid="pnl-report-error"
      >
        <div class="flex flex-wrap items-center justify-between gap-3">
          <span>{{ t('history.pnl.error', { message: error }) }}</span>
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

      <RuiProgress
        v-if="loading && summary && !isInvalidCustomRange"
        variant="indeterminate"
        color="primary"
        data-testid="pnl-report-reloading"
      />

      <PnlHealthAlerts
        :health="hideReportContent ? undefined : summary?.health"
        :num-unpriced-events="hideReportContent ? 0 : (summary?.totals.numUnpricedEvents ?? 0)"
        :processing-state="processingState"
        :processing-failure="processingFailure"
        :from-timestamp="loadedFilter?.fromTimestamp"
        :to-timestamp="loadedFilter?.toTimestamp"
        @process-now="processNow()"
      />

      <div
        v-if="summary && !hideReportContent"
        class="flex flex-col gap-4 transition-opacity"
        :class="{ 'opacity-60 pointer-events-none': loading }"
        :aria-busy="loading"
        data-testid="pnl-report-content"
      >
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
          <p
            v-if="summary.unruledEventsCount > 0"
            class="max-w-md text-sm text-rui-warning"
            data-testid="pnl-empty-unruled-note"
          >
            {{ t('history.pnl.empty.unruled_note', { count: summary.unruledEventsCount }, summary.unruledEventsCount) }}
          </p>
          <RouterLink
            :to="emptyEventsRoute"
            class="mt-1 inline-flex items-center gap-1 text-sm font-medium text-rui-primary hover:underline"
            data-testid="pnl-empty-inspect-events"
          >
            {{ t('history.pnl.empty.inspect_events') }}
            <RuiIcon
              name="lu-arrow-up-right"
              size="16"
            />
          </RouterLink>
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
            :from-timestamp="loadedFilter?.fromTimestamp"
            :to-timestamp="loadedFilter?.toTimestamp"
          />
        </template>

        <PnlRulesAndSettingsSection
          v-if="showRulesAndSettings"
          :settings="summary.settings"
          :applied-rules="summary.appliedRules"
          :rules-attribution-complete="summary.rulesAttributionComplete"
          :unruled-events-count="summary.unruledEventsCount"
          :profit-currency="summary.profitCurrency"
        />
      </div>
    </div>

    <ConfirmDialog
      :display="showRecalculateConfirm"
      :title="t('history.pnl.actions.recalculate_confirm_title')"
      :message="t('history.pnl.actions.recalculate_confirm_message')"
      :primary-action="t('history.pnl.actions.recalculate')"
      confirm-type="warning"
      :disabled="isProcessing"
      :loading="isProcessing"
      data-testid="pnl-recalculate-confirm-dialog"
      @confirm="confirmRecalculate()"
      @cancel="closeRecalculateConfirm()"
    />
  </TablePageLayout>
</template>
