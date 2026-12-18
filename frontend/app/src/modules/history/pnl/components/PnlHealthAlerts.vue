<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { RuiAlert, RuiButton } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { IssueKind } from '@/modules/history/data-issues/constants';
import { DataIssuesFilterKeys, DataIssuesPnlScopeKeys } from '@/modules/history/data-issues/data-issue-filter-keys';
import { dataIssuesRoute as buildDataIssuesRoute } from '@/modules/history/data-issues/transforms';
import { useDataIssuesFormat } from '@/modules/history/data-issues/use-data-issues-format';
import { buildCostBasisEventsRoute } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import PnlActionLink from '@/modules/history/pnl/components/PnlActionLink.vue';
import PnlUnruledEvents from '@/modules/history/pnl/components/PnlUnruledEvents.vue';
import { formatUtcDate, isStaleAfterPeriod } from '@/modules/history/pnl/pnl-period';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const {
  filter,
  processingFailure,
  processingState,
  summary,
  updating = false,
} = defineProps<{
  filter?: PnlSummaryFilter;
  processingFailure?: string;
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
const unruledRef = useTemplateRef<InstanceType<typeof PnlUnruledEvents>>('unruledRef');
const unruledDialogOpen = ref<boolean>(false);
const { kindLabel } = useDataIssuesFormat();

const hasRealizedEvents = computed<boolean>(() => (summary?.totals.numEvents ?? 0) > 0);
const isStale = computed<boolean>(() => Boolean(summary?.health.stale));
const isProcessing = computed<boolean>(() => processingState === ProcessingState.RUNNING);
const openDataIssuesTotal = computed<number>(() => summary?.health.openDataIssues.total ?? 0);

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

interface ProcessingFeedback {
  alertTestId: string;
  alertType: 'error' | 'info' | 'warning';
  message: string;
  statusTestId: string;
  title?: string;
}

const numUnpricedEvents = computed<number>(() => summary?.totals.numUnpricedEvents ?? 0);
const unruledEventsCount = computed<number>(() => summary?.unruledEventsCount ?? 0);
const showUnruledEvents = computed<boolean>(() => get(hasRealizedEvents) && get(unruledEventsCount) > 0);

const showIncompleteInputs = computed<boolean>(() =>
  (Boolean(summary) && (
    get(numUnpricedEvents) > 0 || get(openDataIssuesTotal) > 0 || get(showUnruledEvents) || Boolean(summary?.unruledEvents.length)
  )) || get(unruledDialogOpen));

const processingFeedback = computed<ProcessingFeedback | null>(() => {
  switch (processingState) {
    case ProcessingState.RUNNING:
      return {
        alertTestId: 'pnl-processing-running-alert',
        alertType: 'info',
        message: t('history.pnl.health.process_running'),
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
    case ProcessingState.RUN_FAILED:
      return {
        alertTestId: 'pnl-processing-status-alert',
        alertType: 'error',
        message: processingFailure ? t('history.pnl.health.run_failed_reason', { message: processingFailure }) : t('history.pnl.health.run_failed'),
        statusTestId: 'pnl-process-failed',
      };
    case ProcessingState.FAILED:
      return {
        alertTestId: 'pnl-processing-status-alert',
        alertType: 'error',
        message: t('history.pnl.health.process_failed', { message: processingFailure }),
        statusTestId: 'pnl-process-failed',
      };
    default:
      return null;
  }
});

const openIssueEntries = computed<Array<[string, number]>>(() =>
  Object.entries(summary?.health.openDataIssues.byKind ?? {}).filter(([, count]) => count > 0));

const issueBreakdownText = computed<string>(() =>
  get(openIssueEntries)
    .map(([kind, count]) => `${count} ${kindLabel(kind)}`)
    .join(', '));

const missingPrices = computed<number>(() => summary?.health.openDataIssues.byKind[IssueKind.MISSING_PRICE] ?? 0);

const pnlScopeQuery = computed<Record<string, string>>(() => {
  const { fromTimestamp, toTimestamp } = filter ?? {};
  return {
    [DataIssuesPnlScopeKeys.SCOPE]: 'true',
    ...(fromTimestamp !== undefined ? { [DataIssuesPnlScopeKeys.START]: String(fromTimestamp) } : {}),
    ...(toTimestamp !== undefined ? { [DataIssuesPnlScopeKeys.END]: String(toTimestamp) } : {}),
  };
});

const unpricedEventsRoute = computed<RouteLocationRaw>(() => {
  if (get(missingPrices) > 0) {
    return buildDataIssuesRoute({
      [DataIssuesFilterKeys.KIND]: IssueKind.MISSING_PRICE,
      ...get(pnlScopeQuery),
    });
  }

  return buildCostBasisEventsRoute(filter ?? {});
});

const dataIssuesRoute = computed<RouteLocationRaw>(() => buildDataIssuesRoute(get(pnlScopeQuery)));

function onProcessNow(): void {
  if (updating)
    return;
  emit('process-now');
}

function reviewUnruled(): void {
  get(unruledRef)?.review();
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

  <RuiAlert
    v-if="showIncompleteInputs"
    type="warning"
    class="transition-opacity"
    :class="{ 'opacity-60 pointer-events-none select-none': updating }"
    :aria-busy="updating"
    :inert="updating"
    data-testid="pnl-incomplete-alert"
  >
    <div class="flex flex-col gap-2">
      <span class="font-medium">{{ t('history.pnl.health.incomplete_title') }}</span>
      <div class="flex flex-col gap-1.5 text-sm">
        <div
          v-if="numUnpricedEvents > 0 || missingPrices > 0"
          class="flex flex-wrap items-center justify-between gap-2"
          data-testid="pnl-unpriced-row"
        >
          <div class="flex flex-col gap-1">
            <span v-if="numUnpricedEvents > 0">
              {{ t('history.pnl.health.unpriced_events', { count: numUnpricedEvents }, numUnpricedEvents) }}
            </span>
            <span v-if="missingPrices > 0">
              {{ t('history.pnl.health.price_dependencies', { count: missingPrices }, missingPrices) }}
            </span>
          </div>
          <PnlActionLink
            :to="unpricedEventsRoute"
            :disabled="updating"
            data-testid="pnl-unpriced-link"
            @navigate="emit('review-issues')"
          >
            {{ missingPrices > 0 ? t('history.pnl.health.review_missing_prices') : t('history.pnl.health.inspect_unpriced') }}
          </PnlActionLink>
        </div>

        <div
          v-if="openDataIssuesTotal > missingPrices"
          class="flex flex-wrap items-center justify-between gap-2"
          data-testid="pnl-data-issues-row"
        >
          <span>
            {{ t('history.pnl.health.open_data_issues', { breakdown: issueBreakdownText, count: openDataIssuesTotal }, openDataIssuesTotal) }}
          </span>
          <PnlActionLink
            :to="dataIssuesRoute"
            :disabled="updating"
            data-testid="pnl-data-issues-link"
            @navigate="emit('review-issues')"
          >
            {{ t('history.pnl.health.inspect_data_issues') }}
          </PnlActionLink>
        </div>

        <PnlUnruledEvents
          v-if="summary?.unruledEvents.length || unruledDialogOpen"
          :key="`${filter?.fromTimestamp}:${filter?.toTimestamp}`"
          ref="unruledRef"
          :events="summary?.unruledEvents ?? []"
          :disabled="updating || isProcessing"
          @dialog-open="unruledDialogOpen = $event"
          @saved="emit('rule-saved')"
        />
        <div
          v-else-if="showUnruledEvents"
          class="flex flex-wrap items-center justify-between gap-2"
          data-testid="pnl-unruled-row"
        >
          <span>
            {{ t('history.pnl.health.unruled_events', { count: unruledEventsCount }, unruledEventsCount) }}
          </span>
          <PnlActionLink
            :to="{ name: '/settings/accounting/' }"
            :disabled="updating"
            data-testid="pnl-unruled-rules-link"
          >
            {{ t('history.pnl.health.review_accounting_rules') }}
          </PnlActionLink>
        </div>
      </div>
    </div>
  </RuiAlert>
</template>
