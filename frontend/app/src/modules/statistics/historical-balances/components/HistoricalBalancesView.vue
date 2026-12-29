<script setup lang="ts">
import { RuiAlert, RuiButton, RuiChip, RuiIcon, RuiProgress, RuiTooltip } from '@rotki/ui-library';
import { get, useTimeout, watchImmediate } from '@vueuse/shared';
import dayjs from 'dayjs';
import { storeToRefs } from 'pinia';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';
import TablePageLayout from '@/modules/shell/layout/TablePageLayout.vue';
import HistoricalBalancesAsOf from '@/modules/statistics/historical-balances/components/HistoricalBalancesAsOf.vue';
import HistoricalBalancesFilters from '@/modules/statistics/historical-balances/components/HistoricalBalancesFilters.vue';
import HistoricalBalancesTable from '@/modules/statistics/historical-balances/components/HistoricalBalancesTable.vue';
import HistoricalBalancesWaitingState from '@/modules/statistics/historical-balances/components/HistoricalBalancesWaitingState.vue';
import { useAsOfDate } from '@/modules/statistics/historical-balances/use-as-of-date';
import { useHistoricalBalanceValues } from '@/modules/statistics/historical-balances/use-historical-balance-values';
import { useHistoricalBalancesAt } from '@/modules/statistics/historical-balances/use-historical-balances-at';
import { useHistoricalBalancesExport } from '@/modules/statistics/historical-balances/use-historical-balances-export';
import { ProcessingState, useHistoricalBalancesProcessing } from '@/modules/statistics/historical-balances/use-historical-balances-processing';
import { useHistoricalBalancesView } from '@/modules/statistics/historical-balances/use-historical-balances-view';

const { t } = useI18n({ useScope: 'global' });

const { modelDay, restamp, timestamp } = useAsOfDate();
const {
  empty,
  error,
  groups,
  loadedAt,
  loading,
  needsProcessing,
  provisional,
  refresh,
  running,
  syncing,
  waitingForProcessing,
} = useHistoricalBalancesAt(timestamp);
const shownAt = computed<number>(() => get(loadedAt) ?? get(timestamp));
const { isPending: shownIsToday, start: startLivePricing, stop: stopLivePricing } = useTimeout(
  () => dayjs.unix(get(shownAt)).endOf('day').valueOf() + 1 - Date.now(),
  { controls: true, immediate: false },
);
const { rows: pricedRows } = useHistoricalBalanceValues(groups, shownAt, shownIsToday);
const {
  accounts,
  filtered,
  locations,
  modelAccounts,
  modelLocations,
  modelMode,
  modelSearch,
  rows,
  summary,
} = useHistoricalBalancesView(pricedRows);
const { blockedReason, exportCsv } = useHistoricalBalancesExport({
  accounts: modelAccounts,
  busy: () => get(syncing) || get(running),
  loading,
  locations: modelLocations,
  processingRequired: needsProcessing,
  rows,
  search: modelSearch,
  summary,
  timestamp: shownAt,
});
const { processingPhase, processingProgress } = storeToRefs(useHistoricalBalanceProcessingStore());
const { failure, processNow, state: processingState } = useHistoricalBalancesProcessing();

const isProcessing = computed<boolean>(() =>
  get(running)
  || get(processingState) === ProcessingState.RUNNING
  || (get(processingState) === ProcessingState.DONE && get(loading)),
);

const isBusy = computed<boolean>(() => get(isProcessing) || get(syncing));

const processingFailureMessage = computed<string | undefined>(() => {
  if (get(isBusy))
    return undefined;
  if (get(processingState) === ProcessingState.FAILED)
    return t('historical_balances.processing.failed', { message: get(failure) });
  if (get(processingState) === ProcessingState.RUN_FAILED) {
    const message = get(failure);
    return message
      ? t('historical_balances.processing.run_failed', { message })
      : t('historical_balances.processing.run_failed_generic');
  }
  return undefined;
});

/** A day came back empty after events were processed, so there is nothing left to offer. */
const emptyAfterProcessing = computed<boolean>(() => !get(needsProcessing) && get(processingState) === ProcessingState.DONE);

/** Today's as-of time is now, so a refresh first moves it forward; that change reloads on its own. */
async function reload(): Promise<void> {
  if (!restamp())
    await refresh();
}

watchImmediate(shownAt, (at) => {
  if (dayjs.unix(at).isSame(dayjs(), 'day'))
    startLivePricing();
  else
    stopLivePricing();
}, { flush: 'sync' });
</script>

<template>
  <TablePageLayout :title="[t('navigation_menu.statistics'), t('navigation_menu.statistics_sub.historical_balances')]">
    <template #buttons>
      <RuiTooltip
        :disabled="!blockedReason"
        :open-delay="200"
        :class-names="{ tooltip: 'max-w-64' }"
      >
        <template #activator>
          <RuiButton
            variant="outlined"
            color="primary"
            :disabled="!!blockedReason"
            data-testid="historical-balances-export"
            @click="exportCsv()"
          >
            <template #prepend>
              <RuiIcon name="lu-file-spreadsheet" />
            </template>
            {{ t('historical_balances.export.action') }}
          </RuiButton>
        </template>
        {{ blockedReason }}
      </RuiTooltip>
      <RuiButton
        variant="outlined"
        color="primary"
        :loading="loading"
        data-testid="historical-balances-refresh"
        @click="reload()"
      >
        <template #prepend>
          <RuiIcon name="lu-refresh-cw" />
        </template>
        {{ t('common.refresh') }}
      </RuiButton>
    </template>

    <div class="flex flex-col gap-4">
      <HistoricalBalancesAsOf v-model="modelDay" />

      <RuiAlert
        v-if="provisional || empty"
        :type="provisional ? 'warning' : 'info'"
        data-testid="historical-balances-processing"
      >
        <div class="flex flex-wrap items-center justify-between gap-3">
          <span v-if="provisional">{{ t('historical_balances.processing.message') }}</span>
          <span v-else-if="emptyAfterProcessing">{{ t('historical_balances.processing.done_empty') }}</span>
          <span v-else>{{ t('historical_balances.processing.empty_message') }}</span>
          <RuiButton
            v-if="!emptyAfterProcessing"
            size="sm"
            color="primary"
            :loading="isBusy"
            data-testid="historical-balances-process"
            @click="processNow()"
          >
            {{ t('historical_balances.processing.action') }}
          </RuiButton>
        </div>
        <div
          v-if="!isBusy && processingState === ProcessingState.NOT_STARTED"
          class="mt-2 text-body-2"
          data-testid="historical-balances-process-not-started"
        >
          {{ t('historical_balances.processing.not_started') }}
        </div>
        <div
          v-else-if="processingFailureMessage"
          class="mt-2 text-body-2"
          data-testid="historical-balances-process-failed"
        >
          {{ processingFailureMessage }}
        </div>
      </RuiAlert>

      <RuiAlert
        v-if="error"
        type="error"
        data-testid="historical-balances-error"
      >
        {{ t('historical_balances.error', { message: error }) }}
      </RuiAlert>

      <HistoricalBalancesWaitingState
        v-else-if="waitingForProcessing"
        :processing="isProcessing"
        :syncing="syncing"
        :processing-state="processingState"
        :failure="failure"
        :phase="processingPhase"
        :progress="processingProgress"
        @process="processNow()"
      />

      <div
        v-else-if="rows.length > 0"
        class="flex flex-col gap-1"
        data-testid="historical-balances-total"
      >
        <div class="flex flex-wrap items-center gap-2 text-sm text-rui-text-secondary">
          <i18n-t
            keypath="historical_balances.total.title"
            scope="global"
          >
            <template #date>
              <DateDisplay
                :timestamp="shownAt"
                no-time
              />
            </template>
          </i18n-t>
          <span
            v-if="filtered"
            data-testid="historical-balances-total-filtered"
          >
            {{ t('historical_balances.total.filtered') }}
          </span>
          <RuiChip
            v-if="provisional"
            size="sm"
            variant="outlined"
            color="warning"
            data-testid="historical-balances-provisional-badge"
          >
            {{ t('historical_balances.provisional.badge') }}
          </RuiChip>
        </div>
        <FiatDisplay
          class="self-start min-w-48 text-h5 font-medium leading-8"
          :value="summary.total"
          :loading="summary.pendingCount > 0 && summary.total.isZero()"
        />
        <div
          v-if="summary.pendingCount > 0 || summary.missingCount > 0 || summary.spamCount > 0"
          class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-rui-text-secondary"
        >
          <span
            v-if="summary.pendingCount > 0"
            class="flex items-center gap-1.5"
          >
            <RuiProgress
              variant="indeterminate"
              circular
              size="12"
              thickness="2"
              color="primary"
            />
            {{ t('historical_balances.total.pending', { count: summary.pendingCount }, summary.pendingCount) }}
          </span>
          <span
            v-if="summary.missingCount > 0"
            class="text-rui-warning"
          >
            {{ t('historical_balances.total.missing', { count: summary.missingCount }, summary.missingCount) }}
          </span>
          <span
            v-if="summary.spamCount > 0"
            data-testid="historical-balances-spam-count"
          >
            {{ t('historical_balances.total.spam', { count: summary.spamCount }, summary.spamCount) }}
          </span>
        </div>
        <div
          class="text-xs text-rui-text-secondary"
          data-testid="historical-balances-coverage"
        >
          {{ t('historical_balances.total.coverage') }}
        </div>
      </div>

      <HistoricalBalancesTable
        v-if="!error && !waitingForProcessing"
        :rows="rows"
        :loading="loading"
        :filtered="filtered && !empty"
      >
        <template #toolbar>
          <HistoricalBalancesFilters
            v-model:locations="modelLocations"
            v-model:accounts="modelAccounts"
            v-model:search="modelSearch"
            v-model:mode="modelMode"
            class="w-full"
            :location-options="locations"
            :account-options="accounts"
          />
        </template>
      </HistoricalBalancesTable>
    </div>
  </TablePageLayout>
</template>
