<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { RuiAlert, RuiButton, RuiChip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import ValueDisplay from '@/modules/assets/amount-display/components/ValueDisplay.vue';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import { IssueKind } from '@/modules/history/data-issues/constants';
import {
  type CostBasisLeadKind,
  costBasisLeadKind,
  effectiveBalanceStop,
} from '@/modules/history/data-issues/use-data-issue-cost-basis-context';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';

const { busy = false, issue, reportFromTimestamp } = defineProps<{
  issue: DataIssue;
  busy?: boolean;
  /** Report period start in seconds when PnL-scoped, to flag earlier root causes outside the window. */
  reportFromTimestamp?: number;
}>();

const emit = defineEmits<{
  'open-event': [route: RouteLocationRaw];
  'open-issue': [issueId: number];
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();

const context = computed<DataIssue['missingCostBasisContext']>(() =>
  issue.kind === IssueKind.MISSING_COST_BASIS ? issue.missingCostBasisContext : undefined);

const lead = computed<CostBasisLeadKind | undefined>(() => {
  const ctx = get(context);
  return ctx ? costBasisLeadKind(ctx, issue.id) : undefined;
});

const stop = computed(() => {
  const ctx = get(context);
  return ctx ? effectiveBalanceStop(ctx) : undefined;
});

const stopEventRoute = computed<RouteLocationRaw | undefined>(() => {
  const activeStop = get(stop);
  if (!activeStop?.groupIdentifier)
    return undefined;
  return {
    name: '/history/events/',
    query: {
      highlightedIssueKind: IssueKind.NEGATIVE_BALANCE,
      highlightedNegativeBalanceEvent: String(activeStop.eventIdentifier),
      targetGroupIdentifier: activeStop.groupIdentifier,
    },
  };
});

function isOutsideReport(timestampMs: number): boolean {
  return reportFromTimestamp !== undefined && timestampMs < reportFromTimestamp * 1000;
}
</script>

<template>
  <template v-if="context">
    <RuiAlert
      v-if="context.rebaseReconciliation"
      type="info"
      class="mt-1"
      data-testid="data-issue-rebase-reconciliation"
    >
      <div class="flex flex-col gap-2 text-xs">
        <p class="font-medium text-rui-text">
          {{ t('data_issues.cost_basis.rebase.title') }}
        </p>
        <p v-if="context.rebaseReconciliation.shortfallsCount > 1">
          {{ t('data_issues.cost_basis.rebase.shared', { count: formatCount(context.rebaseReconciliation.shortfallsCount) }) }}
        </p>
        <dl class="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1">
          <dt>{{ t('data_issues.cost_basis.rebase.uncovered') }}</dt>
          <dd class="text-right">
            <ValueDisplay :value="context.rebaseReconciliation.uncoveredAmount" />
          </dd>
          <dt>{{ t('data_issues.cost_basis.rebase.adjustment') }}</dt>
          <dd class="text-right">
            <ValueDisplay :value="context.rebaseReconciliation.adjustment" />
          </dd>
          <dt>{{ t('data_issues.cost_basis.rebase.unexplained') }}</dt>
          <dd class="text-right">
            <ValueDisplay :value="context.rebaseReconciliation.unexplainedAmount" />
          </dd>
        </dl>
        <p>{{ t('data_issues.cost_basis.rebase.provisional') }}</p>
      </div>
    </RuiAlert>
    <p
      v-if="stop && stop.issueId === null && !stop.groupIdentifier"
      class="text-xs text-rui-text-secondary"
    >
      {{ t('data_issues.cost_basis.balance_stop_deleted') }}
    </p>
    <RuiAlert
      v-if="lead === 'balance_stop' && stop"
      type="warning"
      class="mt-1"
      data-testid="data-issue-cost-basis-stop-callout"
    >
      <div class="flex flex-col gap-2 text-xs">
        <div class="flex flex-wrap items-center gap-2">
          <span class="font-medium text-rui-text">
            {{ t('data_issues.cost_basis.balance_stop_title') }}
          </span>
          <RuiChip
            v-if="isOutsideReport(stop.timestamp)"
            size="sm"
            variant="tonal"
          >
            {{ t('data_issues.cost_basis.outside_report') }}
          </RuiChip>
        </div>
        <i18n-t
          keypath="data_issues.cost_basis.balance_stop_callout"
          tag="p"
          scope="global"
        >
          <template #date>
            <DateDisplay
              :timestamp="stop.timestamp"
              milliseconds
              no-time
            />
          </template>
          <template #amount>
            <ValueDisplay :value="stop.negativeAmount" />
          </template>
        </i18n-t>
        <p v-if="context.openIssuesCount > 1">
          {{ t('data_issues.cost_basis.shared_count', { count: formatCount(context.openIssuesCount) }, context.openIssuesCount) }}
        </p>
        <div class="flex flex-wrap items-center gap-2 pt-0.5">
          <RuiButton
            v-if="stop.issueId !== null"
            color="primary"
            size="sm"
            :disabled="busy"
            data-testid="data-issue-cost-basis-review-stop"
            @click="emit('open-issue', stop.issueId)"
          >
            {{ t('data_issues.cost_basis.review_negative_balance') }}
          </RuiButton>
          <RuiButton
            v-else-if="stopEventRoute"
            color="primary"
            variant="outlined"
            size="sm"
            :disabled="busy"
            data-testid="data-issue-cost-basis-open-stop-event"
            @click="emit('open-event', stopEventRoute)"
          >
            {{ t('data_issues.detail.open_event', { id: stop.eventIdentifier }) }}
          </RuiButton>
        </div>
      </div>
    </RuiAlert>

    <div
      v-else-if="lead === 'first_shortfall'"
      class="mt-1 flex flex-col gap-2 rounded-rui-card border border-default bg-rui-surface p-3 text-xs"
      data-testid="data-issue-cost-basis-shortfall-callout"
    >
      <div class="flex flex-wrap items-center gap-2">
        <span class="font-medium text-rui-text">
          {{ t('data_issues.cost_basis.earlier_shortfall_title') }}
        </span>
        <RuiChip
          v-if="isOutsideReport(context.firstShortfall.timestamp)"
          size="sm"
          variant="tonal"
        >
          {{ t('data_issues.cost_basis.outside_report') }}
        </RuiChip>
      </div>
      <i18n-t
        keypath="data_issues.cost_basis.earlier_shortfall_callout"
        tag="p"
        scope="global"
        class="text-rui-text-secondary"
      >
        <template #date>
          <DateDisplay
            :timestamp="context.firstShortfall.timestamp"
            milliseconds
            no-time
          />
        </template>
      </i18n-t>
      <p
        v-if="context.openIssuesCount > 1"
        class="text-rui-text-secondary"
      >
        {{ t('data_issues.cost_basis.shared_count', { count: formatCount(context.openIssuesCount) }, context.openIssuesCount) }}
      </p>
      <div class="flex flex-wrap items-center gap-2 pt-0.5">
        <RuiButton
          color="primary"
          size="sm"
          :disabled="busy"
          data-testid="data-issue-cost-basis-review-first"
          @click="emit('open-issue', context.firstShortfall.issueId)"
        >
          {{ t('data_issues.cost_basis.review_first_shortfall') }}
        </RuiButton>
        <RuiButton
          v-if="context.balanceMismatch"
          color="primary"
          variant="outlined"
          size="sm"
          :disabled="busy"
          data-testid="data-issue-cost-basis-review-mismatch"
          @click="emit('open-issue', context.balanceMismatch.issueId)"
        >
          {{ t('data_issues.cost_basis.review_balance_mismatch') }}
        </RuiButton>
      </div>
    </div>

    <div
      v-else-if="lead === 'balance_mismatch' && context.balanceMismatch"
      class="mt-1 flex flex-col gap-2 rounded-rui-card border border-default bg-rui-surface p-3 text-xs"
      data-testid="data-issue-cost-basis-mismatch-callout"
    >
      <p class="text-rui-text-secondary">
        {{ t('data_issues.cost_basis.balance_mismatch_callout') }}
      </p>
      <div>
        <RuiButton
          color="primary"
          variant="outlined"
          size="sm"
          :disabled="busy"
          data-testid="data-issue-cost-basis-review-mismatch"
          @click="emit('open-issue', context.balanceMismatch.issueId)"
        >
          {{ t('data_issues.cost_basis.review_balance_mismatch') }}
        </RuiButton>
      </div>
    </div>

    <p
      v-else-if="lead === 'self' && context.openIssuesCount > 1"
      class="mt-1 text-xs text-rui-text-secondary"
      data-testid="data-issue-cost-basis-self-note"
    >
      {{ t('data_issues.cost_basis.earliest_self', { count: formatCount(context.openIssuesCount) }, context.openIssuesCount) }}
    </p>
  </template>
</template>
