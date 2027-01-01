<script setup lang="ts">
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { RemediationTimelineItem } from '@/modules/history/data-issues/types';
import type { InlineRemediationAction, RemediationRequest } from '@/modules/history/data-issues/use-data-issue-remediation-actions';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, onWatcherCleanup, ref, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import AccountingAssistant from '@/modules/history/data-issues/components/AccountingAssistant.vue';
import DataIssueAuditSection from '@/modules/history/data-issues/components/DataIssueAuditSection.vue';
import DataIssueBalanceDivergence from '@/modules/history/data-issues/components/DataIssueBalanceDivergence.vue';
import DataIssueDetailFooter from '@/modules/history/data-issues/components/DataIssueDetailFooter.vue';
import DataIssueDetailHeader from '@/modules/history/data-issues/components/DataIssueDetailHeader.vue';
import DataIssueDetailSummary from '@/modules/history/data-issues/components/DataIssueDetailSummary.vue';
import DataIssuePriceEvents from '@/modules/history/data-issues/components/DataIssuePriceEvents.vue';
import DataIssueRemediationTimeline from '@/modules/history/data-issues/components/DataIssueRemediationTimeline.vue';
import { toTimelineItems } from '@/modules/history/data-issues/transforms';
import { dataIssueDivergenceKey } from '@/modules/history/data-issues/use-data-issue-divergence-store';

/**
 * One issue's detail body, shared by both of its containers: the drawer on the data-issues page and
 * the bottom sheet in the pinned rail. Owns no open state, emitting `close` for each to interpret.
 */
const spamOpen = defineModel<boolean>('spamOpen', { default: false });

const { activeAction, issue, busy: actionBusy = false, failure, focusOnOpen = false, reviewContext, spamAssessment, succeededAction } = defineProps<{
  activeAction?: InlineRemediationAction;
  /** The inline action that last succeeded on the issue shown, said beside its buttons. */
  succeededAction?: InlineRemediationAction;
  issue?: DataIssue;
  /** The pinned sheet manages its own focus. */
  focusOnOpen?: boolean;
  busy?: boolean;
  /** The last failed dismiss or retry on the issue shown, passed on to the footer that names it. */
  failure?: InstanceType<typeof DataIssueDetailFooter>['$props']['failure'];
  /** Related-issue return target and PnL period start carried by the enclosing review surface. */
  reviewContext?: { previousIssueId?: number; reportFromTimestamp?: number };
  /** Local spam model estimate for the issue's ERC-20 asset, forwarded to the header subject bar. */
  spamAssessment?: InstanceType<typeof DataIssueDetailHeader>['$props']['spamAssessment'];
}>();

const emit = defineEmits<{
  'close': [];
  'dismiss': [id: number];
  'escape': [event: KeyboardEvent];
  'open-issue': [issueId: number];
  'remediate': [request: RemediationRequest];
  'reopen': [id: number];
  'retry': [id: number];
  'resolve': [id: number];
  'return-previous': [];
  'review': [item: RemediationTimelineItem];
}>();

const { t } = useI18n({ useScope: 'global' });

const confirmingSpam = ref<boolean>(false);
const content = useTemplateRef<HTMLDivElement>('content');

const busy = computed<boolean>(() => actionBusy || get(confirmingSpam));
const timeline = computed<RemediationTimelineItem[]>(() => (issue ? toTimelineItems(issue) : []));

const hasInvestigation = computed<boolean>(() => issue?.autoRemediationAttempts.some(attempt => attempt.strategy === 'balance_divergence') ?? false);

watch([content, () => focusOnOpen], ([element, focus]) => {
  if (!element || !focus)
    return;

  const opener = document.activeElement;
  element.focus({ preventScroll: true });
  onWatcherCleanup(() => {
    if (opener instanceof HTMLElement && opener.isConnected && element.contains(document.activeElement))
      opener.focus({ preventScroll: true });
  });
}, { flush: 'post' });
</script>

<template>
  <div
    v-if="issue"
    ref="content"
    :tabindex="focusOnOpen ? -1 : undefined"
    class="flex flex-col h-full"
    data-testid="data-issue-detail-content"
    @keydown.esc="emit('escape', $event)"
  >
    <DataIssueDetailHeader
      v-model:spam-open="spamOpen"
      v-model:confirming-spam="confirmingSpam"
      :busy="busy"
      :issue="issue"
      :spam-assessment="spamAssessment"
      @close="emit('close')"
    />

    <div
      v-if="reviewContext?.previousIssueId"
      class="flex items-center border-b border-rui-divider px-4 py-1.5"
      data-testid="data-issue-return-previous-bar"
    >
      <RuiButton
        variant="text"
        color="primary"
        size="sm"
        class="-ml-2"
        :disabled="busy"
        data-testid="data-issue-return-previous"
        @click="emit('return-previous')"
      >
        <template #prepend>
          <RuiIcon
            name="lu-arrow-left"
            size="14"
          />
        </template>
        {{ t('data_issues.cost_basis.back_to_issue', { id: reviewContext.previousIssueId }) }}
      </RuiButton>
    </div>

    <div class="flex flex-col p-4 overflow-y-auto grow between:border-t between:border-rui-divider between:mt-4 between:pt-4">
      <DataIssueDetailSummary
        :issue="issue"
        :active-action="activeAction"
        :succeeded-action="succeededAction"
        :busy="busy"
        :report-from-timestamp="reviewContext?.reportFromTimestamp"
        @close="emit('close')"
        @open-issue="emit('open-issue', $event)"
        @remediate="emit('remediate', $event)"
      />

      <DataIssuePriceEvents
        v-if="issue.missingPriceImpact"
        :key="`${issue.id}-${issue.missingPriceImpact.direct}-${issue.missingPriceImpact.affectedEventIds.join(',')}`"
        :impact="issue.missingPriceImpact"
        :source-id="issue.eventIdentifier"
        @navigate="emit('close')"
      />

      <DataIssueBalanceDivergence
        v-if="!hasInvestigation"
        :key="dataIssueDivergenceKey(issue)"
        :issue="issue"
        :busy="busy"
        @navigate="emit('close')"
      />

      <p
        v-if="timeline.length === 0"
        class="mt-3! border-t-0! pt-0! text-xs text-rui-text-secondary"
        data-testid="data-issue-no-attempts"
      >
        {{ t('data_issues.detail.no_attempts') }}
      </p>
      <section
        v-else
        class="flex flex-col gap-2"
      >
        <h3 class="text-xs font-medium text-rui-text-secondary">
          {{ t('data_issues.detail.remediation_history') }}
        </h3>
        <DataIssueRemediationTimeline
          :items="timeline"
          @review="emit('review', $event)"
        >
          <template #divergence>
            <DataIssueBalanceDivergence
              :key="dataIssueDivergenceKey(issue)"
              :issue="issue"
              :busy="busy"
              @navigate="emit('close')"
            />
          </template>
        </DataIssueRemediationTimeline>
      </section>

      <AccountingAssistant :context="{ id: issue.id, kind: issue.kind }" />
      <DataIssueAuditSection :issue="issue" />
    </div>

    <DataIssueDetailFooter
      :issue="issue"
      :busy="busy"
      :failure="failure"
      @dismiss="emit('dismiss', $event)"
      @reopen="emit('reopen', $event)"
      @retry="emit('retry', $event)"
      @resolve="emit('resolve', $event)"
    />
  </div>
</template>
