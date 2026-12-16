<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { MessageKey } from '@/message-key';
import type { ReconciliationBucket } from '@/modules/history/reconciliation/schemas';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import { highlightedIssueKindQuery } from '@/modules/history/data-issues/transforms';
import ReconciliationAmount from '@/modules/history/reconciliation/components/ReconciliationAmount.vue';
import { blockedReasonLabel, reasonLabel, STATUS_LABEL } from '@/modules/history/reconciliation/messages';
import { bucketEventsRoute as buildBucketEventsRoute } from '@/modules/history/reconciliation/routes';
import {
  amountsFor,
  type BucketAmounts,
  displayStatus,
  type DisplayStatus,
  displayStatusColor,
  displayStatusIcon,
  isHistoryFree,
} from '@/modules/history/reconciliation/use-reconciliation-rows';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';
import TimeAgoDisplay from '@/modules/shell/components/display/TimeAgoDisplay.vue';

const { bucket, location, locationLabel = null } = defineProps<{
  bucket: ReconciliationBucket;
  location?: string;
  locationLabel?: string | null;
}>();

const emit = defineEmits<{
  'inspect-trace': [bucket: ReconciliationBucket];
  'mark-spam': [bucket: ReconciliationBucket];
  'open-issue': [issueId: number];
}>();

const { t } = useI18n({ useScope: 'global' });
const { matchChain } = useSupportedChains();

const status = computed<DisplayStatus>(() => displayStatus(bucket.status));
const amounts = computed<BucketAmounts>(() => amountsFor(bucket));

const statusLabel = computed<string>(() => t(STATUS_LABEL[get(status)]));
const statusIcon = computed<string>(() => displayStatusIcon(get(status)));
const statusColor = computed<string>(() => displayStatusColor(get(status)));

const explanationKey = computed<MessageKey>(() => reasonLabel(bucket));
const blockedReasonKey = computed<MessageKey>(() => blockedReasonLabel(bucket));

const comparedAt = computed<number | null>(() => get(amounts).comparedAt);
/**
 * Shown only for a row with neither a saved comparison nor a stop: a comparison's own time already
 * dates it, and a blocked row waits on its history, not on a fresher observation.
 */
const observedAt = computed<number | null>(() => get(amounts).observedAt);

/**
 * The stopping event in the events view, kept even when the issue link is missing or dismissed.
 *
 * @remarks
 * The events view pages to an event only through its group, so a stop whose event was deleted
 * (null group) gets no link rather than one that lands on an unfiltered list.
 */
const eventRoute = computed<RouteLocationRaw | undefined>(() => {
  const { stop } = bucket;
  if (!stop?.groupIdentifier)
    return undefined;

  return {
    name: '/history/events/',
    query: {
      asset: bucket.asset,
      highlightedNegativeBalanceEvent: String(stop.eventIdentifier),
      ...highlightedIssueKindQuery(bucket.issueKind),
      targetGroupIdentifier: stop.groupIdentifier,
    },
  };
});

/** Filtered history events link for this bucket, offered whenever there is no stopping-event jump. */
const bucketEventsRoute = computed<RouteLocationRaw>(() => buildBucketEventsRoute({
  asset: bucket.asset,
  isChainAccount: !!location && matchChain(location) !== undefined,
  location,
  locationLabel,
}));

/**
 * Whether the spam action is offered.
 *
 * @remarks
 * Only a token held with no events at all is a spam candidate, and only when it is not a protocol
 * position. A native coin with missing history is a history problem, not spam.
 */
const canMarkSpam = computed<boolean>(() => {
  if (!isHistoryFree(bucket) || bucket.protocol !== null)
    return false;

  const identifier = bucket.asset.toLowerCase();
  return identifier.includes('/erc20:') || identifier.includes('/erc721:') || identifier.includes('/erc1155:');
});

function openIssue(): void {
  if (bucket.issueId !== null)
    emit('open-issue', bucket.issueId);
}
</script>

<template>
  <div
    class="flex flex-col gap-1"
    data-testid="reconciliation-status-cell"
  >
    <div
      class="flex items-center gap-1.5 font-medium"
      :class="statusColor"
    >
      <RuiIcon
        :name="statusIcon"
        size="16"
      />
      <span>{{ statusLabel }}</span>
    </div>

    <p class="text-xs text-rui-text-secondary !m-0">
      <i18n-t
        v-if="bucket.status === 'blocked' && bucket.stop"
        :keypath="blockedReasonKey"
        scope="global"
        tag="span"
        data-testid="reconciliation-blocked-reason"
      >
        <template #amount>
          <ReconciliationAmount
            :amount="bucket.stop.negativeAmount"
            :asset="bucket.asset"
            class="font-medium"
          />
        </template>
        <template #date>
          <DateDisplay
            :timestamp="bucket.stop.eventTimestamp"
            milliseconds
            no-time
          />
        </template>
      </i18n-t>
      <span v-else>{{ t(explanationKey) }}</span>
    </p>

    <div
      v-if="comparedAt !== null"
      class="text-xs text-rui-text-disabled"
    >
      <i18n-t
        keypath="data_issues.reconciliation.compared_at"
        scope="global"
        tag="span"
      >
        <template #time>
          <TimeAgoDisplay :timestamp="comparedAt" />
        </template>
      </i18n-t>
    </div>
    <div
      v-else-if="observedAt !== null && bucket.status !== 'blocked'"
      class="text-xs text-rui-text-disabled"
    >
      <i18n-t
        keypath="data_issues.reconciliation.observed_at"
        scope="global"
        tag="span"
      >
        <template #time>
          <TimeAgoDisplay :timestamp="observedAt" />
        </template>
      </i18n-t>
    </div>

    <div class="flex flex-wrap items-center gap-1 mt-1 -ml-2">
      <RuiButton
        v-if="bucket.issueId !== null"
        size="sm"
        variant="text"
        color="primary"
        data-testid="reconciliation-open-issue"
        @click="openIssue()"
      >
        {{ t('data_issues.reconciliation.action.open_issue') }}
      </RuiButton>
      <RuiButton
        v-if="canMarkSpam"
        size="sm"
        variant="text"
        color="error"
        data-testid="reconciliation-mark-spam"
        @click="emit('mark-spam', bucket)"
      >
        {{ t('data_issues.reconciliation.action.mark_spam') }}
      </RuiButton>
      <RouterLink
        v-if="eventRoute"
        :to="eventRoute"
        data-testid="reconciliation-view-event"
      >
        <RuiButton
          size="sm"
          variant="text"
          color="primary"
          tabindex="-1"
        >
          {{ t('data_issues.reconciliation.action.view_event') }}
        </RuiButton>
      </RouterLink>
      <RouterLink
        v-else
        :to="bucketEventsRoute"
        data-testid="reconciliation-view-events"
      >
        <RuiButton
          size="sm"
          variant="text"
          color="primary"
          tabindex="-1"
        >
          {{ t('data_issues.reconciliation.action.view_events') }}
        </RuiButton>
      </RouterLink>
      <RuiButton
        size="sm"
        variant="text"
        color="primary"
        data-testid="reconciliation-inspect-trace"
        @click="emit('inspect-trace', bucket)"
      >
        {{ t('data_issues.reconciliation.action.inspect_trace') }}
      </RuiButton>
      <span
        v-if="bucket.status === 'mismatch' && bucket.issueId === null"
        class="text-xs text-rui-text-secondary"
        data-testid="reconciliation-mismatch-hint"
      >
        {{ t('data_issues.reconciliation.action.sync_hint') }}
      </span>
    </div>
  </div>
</template>
