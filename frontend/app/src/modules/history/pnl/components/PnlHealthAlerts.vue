<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlHealth } from '@/modules/history/pnl/types';
import { RuiAlert, RuiButton, RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { IssueKind } from '@/modules/history/data-issues/constants';
import { DataIssuesFilterKeys } from '@/modules/history/data-issues/data-issue-filter-keys';
import { dataIssuesRoute as buildDataIssuesRoute } from '@/modules/history/data-issues/transforms';
import { useDataIssuesFormat } from '@/modules/history/data-issues/use-data-issues-format';
import { buildCostBasisEventsRoute } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import { isStaleAfterPeriod, UTC_MONTH_SHORT } from '@/modules/history/pnl/pnl-period';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const {
  fromTimestamp,
  hasRealizedEvents = true,
  health,
  numUnpricedEvents = 0,
  processingFailure,
  processingState,
  toTimestamp,
  unruledEventsCount = 0,
} = defineProps<{
  fromTimestamp?: number;
  hasRealizedEvents?: boolean;
  health?: PnlHealth;
  numUnpricedEvents?: number;
  processingFailure?: string;
  processingState: ProcessingState;
  toTimestamp?: number;
  unruledEventsCount?: number;
}>();

const emit = defineEmits<{
  'process-now': [];
}>();

const { t } = useI18n({ useScope: 'global' });
const { kindLabel } = useDataIssuesFormat();

const isStale = computed<boolean>(() => Boolean(health?.stale));
const openDataIssuesTotal = computed<number>(() => health?.openDataIssues.total ?? 0);

const unprocessedFromDate = computed<string | null>(() => {
  const ts = health?.unprocessedFromTs;
  if (ts === null || ts === undefined || !Number.isFinite(ts) || ts <= 0)
    return null;
  const date = new Date(ts);
  return `${UTC_MONTH_SHORT[date.getUTCMonth()]} ${date.getUTCDate()}, ${date.getUTCFullYear()} · UTC`;
});

const staleAfterPeriod = computed<boolean>(() =>
  get(isStale) && isStaleAfterPeriod(health?.unprocessedFromTs, toTimestamp));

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

const showUnruledEvents = computed<boolean>(() => hasRealizedEvents && unruledEventsCount > 0);

const showIncompleteInputs = computed<boolean>(() =>
  Boolean(health && (numUnpricedEvents > 0 || health.openDataIssues.total > 0 || get(showUnruledEvents))));

const showStandaloneProcessingRunning = computed<boolean>(() =>
  !get(isStale) && processingState === ProcessingState.RUNNING);

const showStandaloneProcessingFeedback = computed<boolean>(() =>
  !get(isStale) && (processingState === ProcessingState.NOT_STARTED || processingState === ProcessingState.FAILED));

const openIssueEntries = computed<Array<[string, number]>>(() =>
  Object.entries(health?.openDataIssues.byKind ?? {}).filter(([, count]) => count > 0));

const issueBreakdownText = computed<string>(() =>
  get(openIssueEntries)
    .map(([kind, count]) => `${count} ${kindLabel(kind)}`)
    .join(', '));

const hasOpenMissingPriceIssues = computed<boolean>(() =>
  (health?.openDataIssues.byKind[IssueKind.MISSING_PRICE] ?? 0) > 0);

const unpricedEventsRoute = computed<RouteLocationRaw>(() => {
  if (get(hasOpenMissingPriceIssues)) {
    return buildDataIssuesRoute({
      [DataIssuesFilterKeys.KIND]: IssueKind.MISSING_PRICE,
      ...(toTimestamp !== undefined ? { [DataIssuesFilterKeys.END]: String(toTimestamp) } : {}),
    });
  }

  return buildCostBasisEventsRoute({ fromTimestamp, toTimestamp });
});

const dataIssuesRoute = computed<RouteLocationRaw>(() => {
  const kinds = get(openIssueEntries).map(([kind]) => kind);
  return buildDataIssuesRoute({
    ...(kinds.length > 0 ? { [DataIssuesFilterKeys.KIND]: kinds } : {}),
    ...(toTimestamp !== undefined ? { [DataIssuesFilterKeys.END]: String(toTimestamp) } : {}),
  });
});
</script>

<template>
  <RuiAlert
    v-if="isStale"
    :type="staleAlertType"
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
        :loading="processingState === ProcessingState.RUNNING"
        data-testid="pnl-process-now"
        @click="emit('process-now')"
      >
        {{ t('history.pnl.health.process_now') }}
      </RuiButton>
    </div>
    <div
      v-if="processingState === ProcessingState.RUNNING"
      class="mt-2 text-sm"
      data-testid="pnl-process-running"
    >
      {{ t('history.pnl.health.process_running') }}
    </div>
    <div
      v-else-if="processingState === ProcessingState.NOT_STARTED"
      class="mt-2 text-sm"
      data-testid="pnl-process-not-started"
    >
      {{ t('history.pnl.health.process_not_started') }}
    </div>
    <div
      v-else-if="processingState === ProcessingState.FAILED"
      class="mt-2 text-sm"
      data-testid="pnl-process-failed"
    >
      {{ t('history.pnl.health.process_failed', { message: processingFailure }) }}
    </div>
  </RuiAlert>

  <RuiAlert
    v-if="showStandaloneProcessingRunning"
    type="info"
    data-testid="pnl-processing-running-alert"
  >
    <div class="text-sm">
      {{ t('history.pnl.health.process_running') }}
    </div>
  </RuiAlert>

  <RuiAlert
    v-if="showStandaloneProcessingFeedback"
    :type="processingState === ProcessingState.FAILED ? 'error' : 'warning'"
    data-testid="pnl-processing-status-alert"
  >
    <div
      v-if="processingState === ProcessingState.NOT_STARTED"
      class="text-sm"
      data-testid="pnl-process-not-started"
    >
      {{ t('history.pnl.health.process_not_started') }}
    </div>
    <div
      v-else
      class="text-sm"
      data-testid="pnl-process-failed"
    >
      {{ t('history.pnl.health.process_failed', { message: processingFailure }) }}
    </div>
  </RuiAlert>

  <RuiAlert
    v-if="showIncompleteInputs"
    type="warning"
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
          <RouterLink
            :to="unpricedEventsRoute"
            class="inline-flex items-center gap-1 text-xs font-medium text-rui-primary hover:underline whitespace-nowrap"
            data-testid="pnl-unpriced-link"
          >
            {{ hasOpenMissingPriceIssues ? t('history.pnl.health.review_missing_prices') : t('history.pnl.health.inspect_unpriced') }}
            <RuiIcon
              name="lu-arrow-up-right"
              size="14"
            />
          </RouterLink>
        </div>

        <div
          v-if="openDataIssuesTotal > 0"
          class="flex flex-wrap items-center justify-between gap-2"
          data-testid="pnl-data-issues-row"
        >
          <span>
            {{ t('history.pnl.health.open_data_issues', { breakdown: issueBreakdownText, count: openDataIssuesTotal }, openDataIssuesTotal) }}
          </span>
          <RouterLink
            :to="dataIssuesRoute"
            class="inline-flex items-center gap-1 text-xs font-medium text-rui-primary hover:underline whitespace-nowrap"
            data-testid="pnl-data-issues-link"
          >
            {{ t('history.pnl.health.inspect_data_issues') }}
            <RuiIcon
              name="lu-arrow-up-right"
              size="14"
            />
          </RouterLink>
        </div>

        <div
          v-if="showUnruledEvents"
          class="flex flex-wrap items-center justify-between gap-2"
          data-testid="pnl-unruled-row"
        >
          <span>
            {{ t('history.pnl.health.unruled_events', { count: unruledEventsCount }, unruledEventsCount) }}
          </span>
          <RouterLink
            :to="{ name: '/settings/accounting/' }"
            class="inline-flex items-center gap-1 text-xs font-medium text-rui-primary hover:underline whitespace-nowrap"
            data-testid="pnl-unruled-rules-link"
          >
            {{ t('history.pnl.health.review_accounting_rules') }}
            <RuiIcon
              name="lu-arrow-up-right"
              size="14"
            />
          </RouterLink>
        </div>
      </div>
    </div>
  </RuiAlert>
</template>
