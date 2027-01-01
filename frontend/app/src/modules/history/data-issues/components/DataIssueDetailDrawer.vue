<script setup lang="ts">
import type { SpamAssessment } from '@/modules/assets/spam/use-spam-assessments';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { RemediationTimelineItem } from '@/modules/history/data-issues/types';
import type { InlineRemediationAction, RemediationRequest } from '@/modules/history/data-issues/use-data-issue-remediation-actions';
import type { NamedFailure } from '@/modules/shell/components/named-failure';
import { RuiNavigationDrawer } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { ref } from 'vue';
import { useI18n } from 'vue-i18n';
import DataIssueDecodingReview from '@/modules/history/data-issues/components/DataIssueDecodingReview.vue';
import DataIssueDetailContent from '@/modules/history/data-issues/components/DataIssueDetailContent.vue';

/**
 * Whether the drawer is showing.
 *
 * @remarks
 * This container is for the full data-issues page. The pinned rail uses a bottom sheet instead,
 * because a drawer opening beside the rail reads as a second, competing surface.
 */
const open = defineModel<boolean>({ required: true });

const { activeAction, busy = false, failure, issue, modalOpen = false, reviewContext, spamAssessment, succeededAction } = defineProps<{
  activeAction?: InlineRemediationAction;
  /** The inline action that last succeeded on this issue, said beside its buttons. */
  succeededAction?: InlineRemediationAction;
  issue?: DataIssue;
  busy?: boolean;
  /** Keeps the drawer stateless while a child remediation dialog is open above it. */
  modalOpen?: boolean;
  /** The last failed dismiss or retry on this issue, named in its detail. */
  failure?: NamedFailure;
  /** Related-issue return target and PnL period start carried by the enclosing review surface. */
  reviewContext?: { previousIssueId?: number; reportFromTimestamp?: number };
  /** Local spam model estimate for the issue's ERC-20 asset. */
  spamAssessment?: SpamAssessment;
}>();

const emit = defineEmits<{
  'dismiss': [id: number];
  'open-issue': [issueId: number];
  'remediate': [request: RemediationRequest];
  'reopen': [id: number];
  'retry': [id: number];
  'resolve': [id: number];
  'return-previous': [];
}>();

const { t } = useI18n({ useScope: 'global' });
const review = ref<RemediationTimelineItem>();
const spamOpen = ref<boolean>(false);

function onEscape(event: KeyboardEvent): void {
  if (event.defaultPrevented || get(spamOpen) || modalOpen || get(review))
    return;
  event.stopPropagation();
  set(open, false);
}
</script>

<template>
  <RuiNavigationDrawer
    v-model="open"
    below-app-bar
    width="min(570px, 100vw)"
    temporary
    :aria-label="t('data_issues.detail.title')"
    :stateless="!!review || modalOpen || spamOpen"
    position="right"
    class="flex flex-col"
    :class-names="{ content: 'flex flex-col' }"
    data-testid="data-issue-detail-drawer"
  >
    <DataIssueDetailContent
      v-model:spam-open="spamOpen"
      :issue="issue"
      :focus-on-open="open"
      :active-action="activeAction"
      :succeeded-action="succeededAction"
      :busy="busy"
      :failure="failure"
      :review-context="reviewContext"
      :spam-assessment="spamAssessment"
      @close="open = false"
      @escape="onEscape($event)"
      @dismiss="emit('dismiss', $event)"
      @open-issue="emit('open-issue', $event)"
      @remediate="emit('remediate', $event)"
      @reopen="emit('reopen', $event)"
      @retry="emit('retry', $event)"
      @resolve="emit('resolve', $event)"
      @return-previous="emit('return-previous')"
      @review="review = $event"
    />
  </RuiNavigationDrawer>
  <DataIssueDecodingReview
    v-model="review"
    :asset="issue?.asset"
    @navigate="open = false"
  />
</template>
