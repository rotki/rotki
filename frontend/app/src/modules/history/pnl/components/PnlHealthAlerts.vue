<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlHealth } from '@/modules/history/pnl/types';
import { RuiAlert, RuiButton, RuiIcon } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { type MessageKey, msg } from '@/message-key';
import { OverlayMode } from '@/modules/history/balances/use-accounting-overlay';
import { IssueKind } from '@/modules/history/data-issues/constants';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const {
  fromTimestamp,
  health,
  numUnpricedEvents,
  processingFailure,
  processingState,
  toTimestamp,
} = defineProps<{
  fromTimestamp?: number;
  health: PnlHealth;
  numUnpricedEvents: number;
  processingFailure?: string;
  processingState: ProcessingState;
  toTimestamp?: number;
}>();

const emit = defineEmits<{
  'process-now': [];
}>();

const ISSUE_KIND_KEYS: Record<IssueKind, MessageKey> = {
  [IssueKind.CURRENT_BALANCE_MISMATCH]: msg.$t('data_issues.kind.current_balance_mismatch'),
  [IssueKind.INVALID_EVENT_AMOUNT]: msg.$t('data_issues.kind.invalid_event_amount'),
  [IssueKind.NEGATIVE_BALANCE]: msg.$t('data_issues.kind.negative_balance'),
  [IssueKind.REBASING_TOKEN]: msg.$t('data_issues.kind.rebasing_token'),
  [IssueKind.UNMATCHED_BRIDGE]: msg.$t('data_issues.kind.unmatched_bridge'),
};

const { t } = useI18n({ useScope: 'global' });

const showIncompleteInputs = computed<boolean>(() =>
  !health.stale && (numUnpricedEvents > 0 || health.openDataIssues.total > 0));

const isKnownIssueKind = (kind: string): kind is IssueKind => kind in ISSUE_KIND_KEYS;

const issueBreakdownText = computed<string>(() =>
  Object.entries(health.openDataIssues.byKind)
    .filter(([, count]) => count > 0)
    .map(([kind, count]) => {
      const label = isKnownIssueKind(kind) ? t(ISSUE_KIND_KEYS[kind]) : kind.replaceAll('_', ' ');
      return `${count} ${label}`;
    })
    .join(', '));

const unpricedEventsRoute = computed<RouteLocationRaw>(() => ({
  name: '/history/events/',
  query: {
    overlay: OverlayMode.COST_BASIS,
    ...(fromTimestamp !== undefined ? { fromTimestamp: String(fromTimestamp) } : {}),
    ...(toTimestamp !== undefined ? { toTimestamp: String(toTimestamp) } : {}),
  },
}));

const dataIssuesRoute: RouteLocationRaw = {
  name: '/history/data-issues/[[tab]]',
  params: { tab: 'issues' },
};
</script>

<template>
  <RuiAlert
    v-if="health.stale"
    type="warning"
    data-testid="pnl-stale-alert"
  >
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-col gap-0.5">
        <span class="font-medium">{{ t('history.pnl.health.stale_title') }}</span>
        <span class="text-sm">{{ t('history.pnl.health.stale_description') }}</span>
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
      v-if="processingState === ProcessingState.NOT_STARTED"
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
    v-else-if="showIncompleteInputs"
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
            {{ t('history.pnl.health.inspect_unpriced') }}
            <RuiIcon
              name="lu-arrow-up-right"
              size="14"
            />
          </RouterLink>
        </div>

        <div
          v-if="health.openDataIssues.total > 0"
          class="flex flex-wrap items-center justify-between gap-2"
          data-testid="pnl-data-issues-row"
        >
          <span>
            {{ t('history.pnl.health.open_data_issues', { breakdown: issueBreakdownText, count: health.openDataIssues.total }, health.openDataIssues.total) }}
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
      </div>
    </div>
  </RuiAlert>
</template>
