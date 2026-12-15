<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlHealth, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { RuiAlert, RuiButton } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { IssueKind } from '@/modules/history/data-issues/constants';
import { DataIssuesFilterKeys } from '@/modules/history/data-issues/data-issue-filter-keys';
import { dataIssuesRoute as buildDataIssuesRoute } from '@/modules/history/data-issues/transforms';
import { useDataIssuesFormat } from '@/modules/history/data-issues/use-data-issues-format';
import { buildCostBasisEventsRoute } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import PnlActionLink from '@/modules/history/pnl/components/PnlActionLink.vue';
import { formatUtcDate, isStaleAfterPeriod } from '@/modules/history/pnl/pnl-period';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const {
  filter,
  hasRealizedEvents = true,
  health,
  numUnpricedEvents = 0,
  processingFailure,
  processingState,
  unruledEventsCount = 0,
  updating = false,
} = defineProps<{
  filter?: PnlSummaryFilter;
  hasRealizedEvents?: boolean;
  health?: PnlHealth;
  numUnpricedEvents?: number;
  processingFailure?: string;
  processingState: ProcessingState;
  unruledEventsCount?: number;
  updating?: boolean;
}>();

const emit = defineEmits<{
  'process-now': [];
}>();

const { locale, t } = useI18n({ useScope: 'global' });
const { kindLabel } = useDataIssuesFormat();

const isStale = computed<boolean>(() => Boolean(health?.stale));
const isProcessing = computed<boolean>(() => processingState === ProcessingState.RUNNING);
const openDataIssuesTotal = computed<number>(() => health?.openDataIssues.total ?? 0);

const unprocessedFromDate = computed<string | null>(() => {
  const ts = health?.unprocessedFromTs;
  if (ts === null || ts === undefined || !Number.isFinite(ts) || ts <= 0)
    return null;
  return `${formatUtcDate(new Date(ts), get(locale))} · UTC`;
});

const staleAfterPeriod = computed<boolean>(() =>
  get(isStale) && isStaleAfterPeriod(health?.unprocessedFromTs, filter?.toTimestamp));

const staleAlertType = computed<'info' | 'warning'>(() => (get(staleAfterPeriod) ? 'info' : 'warning'));

const staleTitle = computed<string>(() =>
  (get(staleAfterPeriod)
    ? t('history.pnl.health.stale_after_period_title')
    : t('history.pnl.health.stale_title')));

const staleDescription = computed<string>(() => {
  const date = get(unprocessedFromDate);
  if (get(staleAfterPeriod) && date) {
    return hasRealizedEvents
      ? t('history.pnl.health.stale_after_period_description', { date })
      : t('history.pnl.health.stale_after_period_description_empty', { date });
  }
  if (!hasRealizedEvents) {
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

const showUnruledEvents = computed<boolean>(() => hasRealizedEvents && unruledEventsCount > 0);

const showIncompleteInputs = computed<boolean>(() =>
  Boolean(health) && (numUnpricedEvents > 0 || get(openDataIssuesTotal) > 0 || get(showUnruledEvents)));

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
  Object.entries(health?.openDataIssues.byKind ?? {}).filter(([, count]) => count > 0));

const issueBreakdownText = computed<string>(() =>
  get(openIssueEntries)
    .map(([kind, count]) => `${count} ${kindLabel(kind)}`)
    .join(', '));

const hasOpenMissingPriceIssues = computed<boolean>(() =>
  (health?.openDataIssues.byKind[IssueKind.MISSING_PRICE] ?? 0) > 0);

const unpricedEventsRoute = computed<RouteLocationRaw>(() => {
  const toTimestamp = filter?.toTimestamp;
  if (get(hasOpenMissingPriceIssues)) {
    return buildDataIssuesRoute({
      [DataIssuesFilterKeys.KIND]: IssueKind.MISSING_PRICE,
      ...(toTimestamp !== undefined ? { [DataIssuesFilterKeys.END]: String(toTimestamp) } : {}),
    });
  }

  return buildCostBasisEventsRoute({ fromTimestamp: filter?.fromTimestamp, toTimestamp });
});

const dataIssuesRoute = computed<RouteLocationRaw>(() => {
  const kinds = get(openIssueEntries).map(([kind]) => kind);
  const toTimestamp = filter?.toTimestamp;
  return buildDataIssuesRoute({
    ...(kinds.length > 0 ? { [DataIssuesFilterKeys.KIND]: kinds } : {}),
    ...(toTimestamp !== undefined ? { [DataIssuesFilterKeys.END]: String(toTimestamp) } : {}),
  });
});

function onProcessNow(): void {
  if (updating)
    return;
  emit('process-now');
}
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
          v-if="numUnpricedEvents > 0"
          class="flex flex-wrap items-center justify-between gap-2"
          data-testid="pnl-unpriced-row"
        >
          <span>
            {{ t('history.pnl.health.unpriced_events', { count: numUnpricedEvents }, numUnpricedEvents) }}
          </span>
          <PnlActionLink
            :to="unpricedEventsRoute"
            :disabled="updating"
            data-testid="pnl-unpriced-link"
          >
            {{ hasOpenMissingPriceIssues ? t('history.pnl.health.review_missing_prices') : t('history.pnl.health.inspect_unpriced') }}
          </PnlActionLink>
        </div>

        <div
          v-if="openDataIssuesTotal > 0"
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
          >
            {{ t('history.pnl.health.inspect_data_issues') }}
          </PnlActionLink>
        </div>

        <div
          v-if="showUnruledEvents"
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
