<script setup lang="ts">
import type { InlineRemediationAction, RemediationRequest } from '@/modules/history/data-issues/use-data-issue-remediation-actions';
import { RuiButton, RuiIcon, type RuiIcons, RuiTooltip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { canResolveManually, canRetry, IssueKind } from '@/modules/history/data-issues/constants';
import { type DataIssue, IncompleteSwapPayload } from '@/modules/history/data-issues/schemas';
import { issueEventIdentifier, issueGroupIdentifier } from '@/modules/history/data-issues/transforms';
import { useAssetMovementMatchingAccess } from '@/modules/history/data-issues/use-issue-retry-state';

const { activeAction, busy = false, compact = false, issue, succeededAction } = defineProps<{
  issue: DataIssue;
  /** Which inline action is currently running for this issue, so its button shows a spinner. */
  activeAction?: InlineRemediationAction;
  /** Which inline action last succeeded on this issue, said beside the buttons. */
  succeededAction?: InlineRemediationAction;
  busy?: boolean;
  compact?: boolean;
}>();

const emit = defineEmits<{
  action: [request: RemediationRequest];
}>();

interface ActionButtonSpec {
  readonly action: InlineRemediationAction;
  readonly disabled?: boolean;
  readonly icon: RuiIcons;
  readonly label: string;
  readonly primary?: boolean;
  readonly tooltip?: string;
}

const { t } = useI18n({ useScope: 'global' });
const { allowed: matchingAllowed } = useAssetMovementMatchingAccess();

function matchTransferButton(primary = false): ActionButtonSpec {
  const matchingDisabled = !get(matchingAllowed);
  return {
    action: 'match_transfer',
    disabled: matchingDisabled,
    icon: 'lu-link',
    label: t('data_issues.inline_actions.match_transfer'),
    primary: primary && !matchingDisabled,
    tooltip: matchingDisabled ? t('data_issues.inline_actions.premium_required') : undefined,
  };
}

function missingPriceButtons(target: DataIssue): ActionButtonSpec[] {
  const list: ActionButtonSpec[] = [];
  if (target.asset || target.priceAsset)
    list.push({ action: 'set_manual_price', icon: 'lu-dollar-sign', label: t('data_issues.inline_actions.set_price'), primary: true });
  if (target.asset && !target.priceAsset)
    list.push({ action: 'ignore_asset', icon: 'lu-eye-off', label: t('data_issues.inline_actions.ignore_asset') });
  if (issueGroupIdentifier(target))
    list.push({ action: 'ignore_group', icon: 'lu-archive', label: t('data_issues.inline_actions.ignore_event') });
  return list;
}

function missingCostBasisButtons(): ActionButtonSpec[] {
  return [
    { action: 'add_acquisition', icon: 'lu-plus', label: t('data_issues.inline_actions.add_acquisition'), primary: true },
    matchTransferButton(false),
    { action: 'confirm_zero_basis', icon: 'lu-check', label: t('data_issues.inline_actions.confirm_zero_basis') },
  ];
}

function incompleteSwapButtons(target: DataIssue): ActionButtonSpec[] {
  const parsed = IncompleteSwapPayload.safeParse(target.payload);
  const canUnignore = parsed.success
    && parsed.data.missingOrExcludedReason === 'ignored_asset'
    && parsed.data.excludedAssets.length > 0;

  const list: ActionButtonSpec[] = [];
  if (canUnignore)
    list.push({ action: 'unignore_asset', icon: 'lu-eye', label: t('data_issues.inline_actions.unignore_asset'), primary: true });
  if (issueGroupIdentifier(target))
    list.push({ action: 'ignore_group', icon: 'lu-archive', label: t('data_issues.inline_actions.ignore_group'), primary: !canUnignore });
  if (issueEventIdentifier(target) !== undefined)
    list.push({ action: 'edit_event', icon: 'lu-pencil', label: t('data_issues.inline_actions.edit_event') });
  list.push(
    { action: 'dismiss_as_standalone', icon: 'lu-check', label: t('data_issues.inline_actions.process_standalone') },
  );
  return list;
}

function unmatchedTransferButtons(target: DataIssue): ActionButtonSpec[] {
  const matchingDisabled = !get(matchingAllowed);
  const premiumTooltip = matchingDisabled ? t('data_issues.inline_actions.premium_required') : undefined;
  const retryButton: ActionButtonSpec[] = canRetry(target.kind, target.state)
    ? [{
        action: 'auto_match_exchange_transfer',
        disabled: matchingDisabled,
        icon: 'lu-refresh-ccw',
        label: t('data_issues.inline_actions.auto_match'),
        tooltip: premiumTooltip,
      }]
    : [];
  return [
    ...retryButton,
    matchTransferButton(true),
    {
      action: 'resolve_as_external',
      disabled: matchingDisabled,
      icon: 'lu-external-link',
      label: t('data_issues.inline_actions.mark_external'),
      tooltip: premiumTooltip,
    },
  ];
}

/** What an action that runs in place says once it worked; the ones that open a dialog say it there. */
const successMessage = computed<string | undefined>(() => {
  switch (succeededAction) {
    case 'auto_match_exchange_transfer':
      return t('data_issues.inline_actions.success.auto_match');
    case 'confirm_zero_basis':
      return t('data_issues.inline_actions.success.confirm_zero_basis');
    case 'dismiss_as_standalone':
      return t('data_issues.inline_actions.success.dismiss_as_standalone');
    case 'ignore_asset':
      return t('data_issues.inline_actions.success.ignore_asset');
    case 'ignore_group':
      return t('data_issues.inline_actions.success.ignore_group');
    case 'resolve_as_external':
      return t('data_issues.inline_actions.success.resolve_as_external');
    case 'unignore_asset':
      return t('data_issues.inline_actions.success.unignore_asset');
    default:
      return undefined;
  }
});

const buttons = computed<ActionButtonSpec[]>(() => {
  if (!canResolveManually(issue.state))
    return [];

  switch (issue.kind) {
    case IssueKind.MISSING_PRICE:
      return missingPriceButtons(issue);
    case IssueKind.MISSING_COST_BASIS:
      return missingCostBasisButtons();
    case IssueKind.INCOMPLETE_SWAP:
      return incompleteSwapButtons(issue);
    case IssueKind.UNMATCHED_EXCHANGE_TRANSFER:
      return unmatchedTransferButtons(issue);
    default:
      return [];
  }
});
</script>

<template>
  <div
    v-if="buttons.length > 0"
    class="flex flex-wrap items-center gap-1.5"
    data-testid="data-issue-inline-actions"
  >
    <RuiTooltip
      v-for="item in buttons"
      :key="item.action"
      :disabled="!item.tooltip"
      :open-delay="300"
    >
      <template #activator>
        <RuiButton
          :size="compact ? 'xs' : 'sm'"
          :variant="item.primary ? undefined : 'outlined'"
          :color="item.primary ? 'primary' : undefined"
          :loading="activeAction === item.action"
          :disabled="busy || item.disabled"
          :data-testid="`data-issue-inline-${item.action}`"
          @click.stop="emit('action', { action: item.action, issue })"
        >
          <template #prepend>
            <RuiIcon
              :name="item.icon"
              size="14"
            />
          </template>
          {{ item.label }}
        </RuiButton>
      </template>
      {{ item.tooltip }}
    </RuiTooltip>
    <p
      v-if="successMessage"
      role="status"
      class="basis-full flex items-center gap-1 text-xs text-rui-success m-0"
      data-testid="data-issue-inline-success"
    >
      <RuiIcon
        name="lu-circle-check"
        size="14"
      />
      {{ successMessage }}
    </p>
  </div>
</template>
