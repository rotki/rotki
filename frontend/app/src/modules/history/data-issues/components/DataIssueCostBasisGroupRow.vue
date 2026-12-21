<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { MissingCostBasisGroup } from '@/modules/history/data-issues/schemas';
import { RuiButton, RuiChip, RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import ValueDisplay from '@/modules/assets/amount-display/components/ValueDisplay.vue';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import { IssueKind } from '@/modules/history/data-issues/constants';
import {
  costBasisLeadKind,
  costBasisTargetIssueId,
  effectiveBalanceStop,
} from '@/modules/history/data-issues/use-data-issue-cost-basis-context';
import HistoryEventAccount from '@/modules/history/events/HistoryEventAccount.vue';
import LocationDisplay from '@/modules/history/LocationDisplay.vue';
import CounterpartyDisplay from '@/modules/shell/components/display/CounterpartyDisplay.vue';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';

const { disabled = false, group, reportFromTimestamp } = defineProps<{
  group: MissingCostBasisGroup;
  disabled?: boolean;
  reportFromTimestamp?: number;
}>();

const emit = defineEmits<{
  'open-event': [route: RouteLocationRaw];
  'open-issue': [issueId: number];
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();

const stop = computed(() => effectiveBalanceStop(group));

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

const targetIssueId = computed<number | undefined>(() => costBasisTargetIssueId(group));
const hasAction = computed<boolean>(() => get(targetIssueId) !== undefined || get(stopEventRoute) !== undefined);

const actionLabel = computed<string>(() => {
  const lead = costBasisLeadKind(group);
  if (lead === 'balance_stop') {
    const activeStop = get(stop);
    if (activeStop && activeStop.issueId === null)
      return t('data_issues.detail.open_event', { id: activeStop.eventIdentifier });
    return t('data_issues.cost_basis.review_negative_balance');
  }
  if (lead === 'balance_mismatch')
    return t('data_issues.cost_basis.review_balance_mismatch');
  return t('data_issues.cost_basis.review_first_shortfall');
});

const outsideReport = computed<boolean>(() => {
  if (reportFromTimestamp === undefined)
    return false;
  const anchorTs = get(stop)?.timestamp ?? group.firstShortfall.timestamp;
  return anchorTs < reportFromTimestamp * 1000;
});

function openTarget(): void {
  const issueId = get(targetIssueId);
  if (issueId !== undefined) {
    emit('open-issue', issueId);
    return;
  }
  const route = get(stopEventRoute);
  if (route)
    emit('open-event', route);
}
</script>

<template>
  <li
    class="flex flex-wrap items-center justify-between gap-3 py-2.5 first:pt-0 last:pb-0"
    data-testid="data-issue-cost-basis-group"
  >
    <div class="flex min-w-0 flex-1 flex-col gap-1">
      <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
        <AssetDetails
          :asset="group.asset"
          :display="{ dense: true }"
        />
        <HistoryEventAccount
          v-if="group.locationLabel"
          :location="group.location"
          :location-label="group.locationLabel"
        />
        <LocationDisplay
          v-else
          :identifier="group.location"
        />
        <CounterpartyDisplay
          v-if="group.protocol"
          class="text-caption text-rui-text-secondary"
          :counterparty="group.protocol"
        />
      </div>
      <div class="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-rui-text-secondary">
        <span
          v-if="stop"
          class="inline-flex items-center gap-1 text-rui-warning"
        >
          <RuiIcon
            name="lu-triangle-alert"
            size="14"
            class="shrink-0"
          />
          <i18n-t
            keypath="data_issues.cost_basis.balance_stop_group"
            tag="span"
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
        </span>
        <i18n-t
          v-else-if="group.balanceMismatch"
          keypath="data_issues.cost_basis.balance_mismatch_group"
          tag="span"
          scope="global"
        >
          <template #date>
            <DateDisplay
              :timestamp="group.balanceMismatch.observedAt"
              milliseconds
              no-time
            />
          </template>
        </i18n-t>
        <i18n-t
          v-else
          keypath="data_issues.cost_basis.first_shortfall_group"
          tag="span"
          scope="global"
        >
          <template #date>
            <DateDisplay
              :timestamp="group.firstShortfall.timestamp"
              milliseconds
              no-time
            />
          </template>
        </i18n-t>
        <RuiChip
          v-if="outsideReport && (stop || !group.balanceMismatch)"
          size="sm"
          variant="tonal"
          data-testid="data-issue-cost-basis-outside-report"
        >
          {{ t('data_issues.cost_basis.outside_report') }}
        </RuiChip>
      </div>
    </div>

    <div class="flex shrink-0 items-center gap-3">
      <span class="text-xs font-medium text-rui-text-secondary tabular-nums">
        {{ t('data_issues.cost_basis.issues_count', { count: formatCount(group.matchingIssuesCount) }, group.matchingIssuesCount) }}
      </span>
      <RuiButton
        v-if="hasAction"
        color="primary"
        variant="outlined"
        size="sm"
        :disabled="disabled"
        data-testid="data-issue-cost-basis-group-action"
        @click="openTarget()"
      >
        {{ actionLabel }}
      </RuiButton>
    </div>
  </li>
</template>
