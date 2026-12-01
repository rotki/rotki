<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { ConfirmQuestion } from '@/modules/shell/components/confirm-question';
import { RuiButton, RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import {
  canDismiss,
  canReopen,
  canResolveManually,
  canRetry,
  IssueKind,
  IssueState,
} from '@/modules/history/data-issues/constants';
import { PremiumFeature, useFeatureAccess } from '@/modules/premium/use-feature-access';
import ConfirmPopover from '@/modules/shell/components/ConfirmPopover.vue';

const { issue, eventRoute } = defineProps<{
  issue: DataIssue;
  eventRoute?: RouteLocationRaw;
}>();

const emit = defineEmits<{
  goto: [route: RouteLocationRaw];
  dismiss: [issue: DataIssue];
  reopen: [issue: DataIssue];
  retry: [issue: DataIssue];
  resolve: [issue: DataIssue];
}>();

const { t } = useI18n({ useScope: 'global' });
const { allowed: matchingAllowed } = useFeatureAccess(PremiumFeature.ASSET_MOVEMENT_MATCHING);

const dismissQuestion = computed<ConfirmQuestion>(() => ({
  confirmLabel: t('data_issues.action.dismiss.label'),
  message: t('data_issues.action.dismiss.confirm.message'),
  title: t('data_issues.action.dismiss.confirm.title'),
}));

const retryRequiresPremium = computed<boolean>(
  () => issue.kind === IssueKind.UNMATCHED_EXCHANGE_TRANSFER && !get(matchingAllowed),
);
const retryDisabled = computed<boolean>(
  () => !canRetry(issue.kind, issue.state) || get(retryRequiresPremium),
);

function onGoto(): void {
  if (eventRoute)
    emit('goto', eventRoute);
}

function onRetry(): void {
  if (get(retryDisabled))
    return;
  emit('retry', issue);
}
</script>

<template>
  <div class="flex items-center gap-0.5">
    <RuiTooltip
      v-if="eventRoute"
      :open-delay="300"
    >
      <template #activator>
        <RuiButton
          variant="text"
          icon
          size="sm"
          :aria-label="t('data_issues.panel.goto_event')"
          data-testid="data-issues-panel-goto-event"
          @click.stop="onGoto()"
        >
          <RuiIcon
            name="lu-arrow-up-right"
            size="16"
          />
        </RuiButton>
      </template>
      {{ t('data_issues.panel.goto_event') }}
    </RuiTooltip>
    <span
      v-if="canDismiss(issue.state)"
      class="contents"
      @click.stop
    >
      <ConfirmPopover
        :question="dismissQuestion"
        @confirm="emit('dismiss', issue)"
      >
        <template #activator="{ attrs }">
          <RuiButton
            variant="text"
            icon
            size="sm"
            :title="t('data_issues.action.dismiss.label')"
            :aria-label="t('data_issues.action.dismiss.label')"
            data-testid="data-issues-panel-dismiss"
            v-bind="attrs"
          >
            <RuiIcon
              name="lu-archive"
              size="16"
            />
          </RuiButton>
        </template>
      </ConfirmPopover>
    </span>
    <RuiTooltip
      v-if="canRetry(issue.kind, issue.state) || issue.state === IssueState.AUTO_REMEDIATING"
      :open-delay="300"
    >
      <template #activator>
        <RuiButton
          variant="text"
          icon
          size="sm"
          :aria-label="t('data_issues.action.retry.label')"
          data-testid="data-issues-panel-retry"
          :disabled="retryDisabled"
          @click.stop="onRetry()"
        >
          <RuiIcon
            name="lu-refresh-ccw"
            size="16"
          />
        </RuiButton>
      </template>
      {{ retryRequiresPremium ? t('data_issues.inline_actions.premium_required') : t('data_issues.action.retry.label') }}
    </RuiTooltip>
    <RuiTooltip
      v-if="canResolveManually(issue.state)"
      :open-delay="300"
    >
      <template #activator>
        <RuiButton
          variant="text"
          icon
          size="sm"
          color="primary"
          :aria-label="t('data_issues.action.resolve.label')"
          data-testid="data-issues-panel-resolve"
          @click.stop="emit('resolve', issue)"
        >
          <RuiIcon
            name="lu-check"
            size="16"
          />
        </RuiButton>
      </template>
      {{ t('data_issues.action.resolve.label') }}
    </RuiTooltip>
    <RuiTooltip
      v-if="canReopen(issue.state)"
      :open-delay="300"
    >
      <template #activator>
        <RuiButton
          variant="text"
          icon
          size="sm"
          color="primary"
          :aria-label="t('data_issues.action.reopen.label')"
          data-testid="data-issues-panel-reopen"
          @click.stop="emit('reopen', issue)"
        >
          <RuiIcon
            name="lu-rotate-ccw"
            size="16"
          />
        </RuiButton>
      </template>
      {{ t('data_issues.action.reopen.label') }}
    </RuiTooltip>
  </div>
</template>
