<script setup lang="ts">
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { IssueDescription } from '@/modules/history/data-issues/types';
import type { InlineRemediationAction, RemediationRequest } from '@/modules/history/data-issues/use-data-issue-remediation-actions';
import { toHumanReadable, toSnakeCase } from '@rotki/common';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { type RouteLocationRaw, useRouter } from 'vue-router';
import { msg } from '@/message-key';
import DataIssueBalanceMismatchSummary from '@/modules/history/data-issues/components/DataIssueBalanceMismatchSummary.vue';
import DataIssueCostBasisContext from '@/modules/history/data-issues/components/DataIssueCostBasisContext.vue';
import DataIssueDescription from '@/modules/history/data-issues/components/DataIssueDescription.vue';
import DataIssueInlineActions from '@/modules/history/data-issues/components/DataIssueInlineActions.vue';
import DataIssueNegativeBalanceSummary from '@/modules/history/data-issues/components/DataIssueNegativeBalanceSummary.vue';
import { IssueKind } from '@/modules/history/data-issues/constants';
import { describeIssue, type NegativeBalanceValues, negativeBalanceValues, relatedEventRoute } from '@/modules/history/data-issues/transforms';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';

const { activeAction, busy = false, issue, reportFromTimestamp, succeededAction } = defineProps<{
  issue: DataIssue;
  activeAction?: InlineRemediationAction;
  succeededAction?: InlineRemediationAction;
  busy?: boolean;
  reportFromTimestamp?: number;
}>();

const emit = defineEmits<{
  'close': [];
  'open-issue': [issueId: number];
  'remediate': [request: RemediationRequest];
}>();

type Amount = IssueDescription['amounts'][string];

interface PayloadEntry {
  readonly key: string;
  readonly label: string;
  readonly value: string;
}

function formatPayloadValue(value: unknown): string {
  if (typeof value === 'object' && value !== null)
    return JSON.stringify(value);
  return String(value);
}

const { t } = useI18n({ useScope: 'global' });
const router = useRouter();

const description = computed<IssueDescription>(() => describeIssue(issue));
const negativeBalance = computed<NegativeBalanceValues | undefined>(() => negativeBalanceValues(issue));

/**
 * Recorded payload entries shown when no dedicated describer matched the issue, excluding
 * `resolution` (rendered separately by `DataIssueAuditSection`).
 */
const fallbackPayloadEntries = computed<PayloadEntry[]>(() => {
  if (get(description).messageKey !== msg.$t('data_issues.description.unknown'))
    return [];
  return Object.entries(issue.payload)
    .filter(([key, value]) => key !== 'resolution' && value !== undefined)
    .map(([key, value]) => ({
      key,
      label: toHumanReadable(toSnakeCase(key), 'sentence'),
      value: formatPayloadValue(value),
    }));
});

/** Balance mismatches and negative balances show their amounts as values; every other kind keeps its sentence. */
const mismatch = computed<{ accruedInterest?: Amount; derived: Amount; observed: Amount; delta: Amount } | undefined>(() => {
  const amounts = get(description).amounts;
  if (issue.kind !== IssueKind.CURRENT_BALANCE_MISMATCH || !amounts.derived || !amounts.observed || !amounts.delta)
    return undefined;
  return { accruedInterest: amounts.accruedInterest, delta: amounts.delta, derived: amounts.derived, observed: amounts.observed };
});

/**
 * Deep-link to the offending history event. Omitted for unmatched exchange transfers because the
 * inline "Match transfer" action above already opens the same matching dialog in place.
 */
const relatedEventLink = computed<RouteLocationRaw | undefined>(() =>
  issue.kind === IssueKind.UNMATCHED_EXCHANGE_TRANSFER ? undefined : relatedEventRoute(issue));

/** Unmatched bridge links open the matching dialog, so they say what they will do. */
const relatedEventLabel = computed<string>(() => {
  if (issue.kind === IssueKind.UNMATCHED_BRIDGE)
    return t('data_issues.detail.match_in_history');
  return t('data_issues.detail.open_event', { id: get(description).eventIdentifier ?? '' });
});

async function goToRelatedEvent(): Promise<void> {
  const link = get(relatedEventLink);
  if (!link)
    return;
  await openEventRoute(link);
}

async function openEventRoute(route: RouteLocationRaw): Promise<void> {
  if (!await router.push(route))
    emit('close');
}
</script>

<template>
  <section class="flex flex-col gap-2">
    <h3 class="text-xs font-medium text-rui-text-secondary">
      {{ t('data_issues.detail.whats_wrong') }}
    </h3>
    <DataIssueBalanceMismatchSummary
      v-if="mismatch"
      v-bind="mismatch"
      :asset="issue.asset ?? undefined"
    />
    <DataIssueNegativeBalanceSummary
      v-else-if="negativeBalance"
      v-bind="negativeBalance"
      :asset="issue.asset ?? undefined"
    />
    <DataIssueDescription
      v-else
      :description="description"
      tag="p"
      class="text-sm text-rui-text"
    />
    <dl
      v-if="fallbackPayloadEntries.length > 0"
      class="mt-1 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 rounded-md bg-rui-grey-50 dark:bg-rui-grey-900 p-2.5 text-xs"
      data-testid="data-issue-fallback-payload"
    >
      <template
        v-for="entry in fallbackPayloadEntries"
        :key="entry.key"
      >
        <dt class="font-medium text-rui-text-secondary">
          {{ entry.label }}
        </dt>
        <dd class="break-all font-mono text-rui-text">
          {{ entry.value }}
        </dd>
      </template>
    </dl>
    <DataIssueCostBasisContext
      :issue="issue"
      :busy="busy"
      :report-from-timestamp="reportFromTimestamp"
      @open-issue="emit('open-issue', $event)"
      @open-event="openEventRoute($event)"
    />
    <DataIssueInlineActions
      :issue="issue"
      :active-action="activeAction"
      :succeeded-action="succeededAction"
      :busy="busy"
      class="mt-1"
      @action="emit('remediate', $event)"
    />
    <div
      v-if="description.eventIdentifier !== undefined"
      class="mt-1 flex flex-wrap items-center justify-between gap-x-2 text-xs text-rui-text-secondary"
    >
      <span data-testid="data-issue-event-date">
        {{ t('data_issues.detail.event_date') }}
        <DateDisplay
          :timestamp="issue.kind === IssueKind.CURRENT_BALANCE_MISMATCH ? issue.tsStart : issue.tsEnd"
          milliseconds
        />
      </span>
      <span
        v-if="issue.kind === IssueKind.CURRENT_BALANCE_MISMATCH"
        data-testid="data-issue-observation-date"
      >
        {{ t('data_issues.detail.observation_date') }}
        <DateDisplay
          :timestamp="issue.tsEnd"
          milliseconds
        />
      </span>
      <RuiButton
        v-if="relatedEventLink"
        variant="text"
        color="primary"
        size="sm"
        class="-mr-2"
        data-testid="data-issue-related-event"
        @click="goToRelatedEvent()"
      >
        {{ relatedEventLabel }}
        <template #append>
          <RuiIcon
            name="lu-arrow-right"
            size="14"
          />
        </template>
      </RuiButton>
    </div>
  </section>
</template>
