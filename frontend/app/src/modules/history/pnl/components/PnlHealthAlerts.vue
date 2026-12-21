<script setup lang="ts">
import type { HistoricalBalanceProcessingProgress } from '@/modules/history/balances/use-historical-balance-processing-store';
import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { RuiAlert, RuiButton } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import PnlIncompleteInputsAlert from '@/modules/history/pnl/components/PnlIncompleteInputsAlert.vue';
import { formatUtcDate, isStaleAfterPeriod } from '@/modules/history/pnl/pnl-period';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const {
  filter,
  processingDetails,
  processingState,
  summary,
  updating = false,
} = defineProps<{
  filter?: PnlSummaryFilter;
  /** Why the last pass failed and how far a running one got. */
  processingDetails?: { failure?: string; progress?: HistoricalBalanceProcessingProgress };
  processingState: ProcessingState;
  summary?: PnlReportSummary;
  updating?: boolean;
}>();

const emit = defineEmits<{
  'process-now': [];
  'review-issues': [];
  'rule-saved': [];
}>();

const { locale, t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();
const incompleteAlert = useTemplateRef<InstanceType<typeof PnlIncompleteInputsAlert>>('incompleteAlert');
const unruledDialogOpen = ref<boolean>(false);

const hasRealizedEvents = computed<boolean>(() => (summary?.totals.numEvents ?? 0) > 0);
const isStale = computed<boolean>(() => Boolean(summary?.health.stale));
const isProcessing = computed<boolean>(() => processingState === ProcessingState.RUNNING);

const unprocessedFromDate = computed<string | null>(() => {
  const ts = summary?.health.unprocessedFromTs;
  if (ts === null || ts === undefined || !Number.isFinite(ts) || ts <= 0)
    return null;
  return `${formatUtcDate(new Date(ts), get(locale))} · UTC`;
});

const staleAfterPeriod = computed<boolean>(() =>
  get(isStale) && isStaleAfterPeriod(summary?.health.unprocessedFromTs, filter?.toTimestamp));

const staleAlertType = computed<'info' | 'warning'>(() => (get(staleAfterPeriod) ? 'info' : 'warning'));

const staleTitle = computed<string>(() =>
  (get(staleAfterPeriod)
    ? t('history.pnl.health.stale_after_period_title')
    : t('history.pnl.health.stale_title')));

const staleDescription = computed<string>(() => {
  const date = get(unprocessedFromDate);
  if (get(staleAfterPeriod) && date) {
    return get(hasRealizedEvents)
      ? t('history.pnl.health.stale_after_period_description', { date })
      : t('history.pnl.health.stale_after_period_description_empty', { date });
  }
  if (!get(hasRealizedEvents)) {
    return date
      ? t('history.pnl.health.stale_description_empty_from', { date })
      : t('history.pnl.health.stale_description_empty');
  }
  if (date)
    return t('history.pnl.health.stale_description_from', { date });
  return t('history.pnl.health.stale_description');
});

const runningMessage = computed<string>(() => {
  const message = get(isStale) && !get(staleAfterPeriod) && get(hasRealizedEvents)
    ? t('history.pnl.health.process_running_partial')
    : t('history.pnl.health.process_running');
  if (!processingDetails?.progress)
    return message;
  return `${message} ${t('history.pnl.health.process_running_progress', {
    current: formatCount(processingDetails.progress.current),
    total: formatCount(processingDetails.progress.total),
  })}`;
});

interface ProcessingFeedback {
  alertTestId: string;
  alertType: 'error' | 'info' | 'warning';
  message: string;
  statusTestId: string;
  title?: string;
}

const processingFeedback = computed<ProcessingFeedback | null>(() => {
  switch (processingState) {
    case ProcessingState.RUNNING:
      return {
        alertTestId: 'pnl-processing-running-alert',
        alertType: 'info',
        message: get(runningMessage),
        statusTestId: 'pnl-process-running',
        title: t('history.pnl.health.process_running_title'),
      };
    case ProcessingState.NOT_STARTED:
      return {
        alertTestId: 'pnl-processing-status-alert',
        alertType: 'warning',
        message: t('history.pnl.health.process_not_started'),
        statusTestId: 'pnl-process-not-started',
      };
    case ProcessingState.FAILED:
      return {
        alertTestId: 'pnl-processing-status-alert',
        alertType: 'error',
        message: t('history.pnl.health.process_failed', { message: processingDetails?.failure }),
        statusTestId: 'pnl-process-failed',
      };
    case ProcessingState.RUN_FAILED:
      return {
        alertTestId: 'pnl-processing-status-alert',
        alertType: 'error',
        message: processingDetails?.failure
          ? t('history.pnl.health.process_run_failed', { message: processingDetails.failure })
          : t('history.pnl.health.process_run_failed_generic'),
        statusTestId: 'pnl-process-run-failed',
      };
    default:
      return null;
  }
});

function onProcessNow(): void {
  if (updating)
    return;
  emit('process-now');
}

function reviewUnruled(): void {
  get(incompleteAlert)?.reviewUnruled();
}

watch(() => `${filter?.fromTimestamp}:${filter?.toTimestamp}`, () => {
  set(unruledDialogOpen, false);
});

defineExpose({ reviewUnruled });
</script>

<template>
  <RuiAlert
    v-if="isStale && !isProcessing"
    :type="staleAlertType"
    class="transition-opacity"
    :class="{ 'opacity-60 pointer-events-none select-none': updating }"
    :aria-busy="updating"
    :inert="updating"
    data-testid="pnl-stale-alert"
  >
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-col gap-0.5">
        <span class="font-medium">{{ staleTitle }}</span>
        <span class="text-sm">{{ staleDescription }}</span>
      </div>
      <RuiButton
        size="sm"
        color="primary"
        :disabled="updating"
        data-testid="pnl-process-now"
        @click="onProcessNow()"
      >
        {{ t('history.pnl.health.process_now') }}
      </RuiButton>
    </div>
    <div
      v-if="processingFeedback"
      class="mt-2 text-sm"
      :data-testid="processingFeedback.statusTestId"
    >
      {{ processingFeedback.message }}
    </div>
  </RuiAlert>

  <RuiAlert
    v-else-if="processingFeedback"
    :type="processingFeedback.alertType"
    :data-testid="processingFeedback.alertTestId"
  >
    <div class="flex flex-col gap-0.5">
      <span
        v-if="processingFeedback.title"
        class="font-medium"
      >
        {{ processingFeedback.title }}
      </span>
      <div
        class="text-sm"
        :data-testid="processingFeedback.statusTestId"
      >
        {{ processingFeedback.message }}
      </div>
    </div>
  </RuiAlert>

  <PnlIncompleteInputsAlert
    v-if="summary || unruledDialogOpen"
    ref="incompleteAlert"
    :filter="filter"
    :open-data-issues="summary?.health.openDataIssues"
    :processing="isProcessing"
    :unpriced-events-count="summary?.totals.numUnpricedEvents ?? 0"
    :unruled-event-groups="summary?.unruledEventGroups ?? []"
    :unruled-events-count="hasRealizedEvents || (summary?.unruledEventGroups.length ?? 0) > 0 ? (summary?.unruledEventsCount ?? 0) : 0"
    :updating="updating"
    @dialog-open="unruledDialogOpen = $event"
    @review-issues="emit('review-issues')"
    @rule-saved="emit('rule-saved')"
  />
</template>
