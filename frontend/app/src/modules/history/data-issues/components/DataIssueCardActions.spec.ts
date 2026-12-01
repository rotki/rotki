import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { RuiTooltip } from '@rotki/ui-library';
import { mount } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent } from 'vue';
import DataIssueCardActions from '@/modules/history/data-issues/components/DataIssueCardActions.vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import ConfirmPopover from '@/modules/shell/components/ConfirmPopover.vue';

const { matchingAllowed } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return { matchingAllowed: ref<boolean>(true) };
});

vi.mock('@/modules/premium/use-feature-access', () => ({
  PremiumFeature: { ASSET_MOVEMENT_MATCHING: 'asset_movement_matching' },
  useFeatureAccess: (): { allowed: typeof matchingAllowed } => ({ allowed: matchingAllowed }),
}));

function createIssue(state: IssueState, kind: IssueKind = IssueKind.REBASING_TOKEN): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: null,
    groupIdentifier: null,
    id: 1,
    kind,
    location: 'ethereum',
    locationLabel: '0x0000000000000000000000000000000000000001',
    payload: {},
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state,
    suggestedActions: [],
    tsEnd: 1710000000,
    tsStart: 1710000000,
  };
}

/** Opens through its activator and renders its content only while open, as the real menu does. */
const RuiMenu = defineComponent({
  emits: ['update:modelValue'],
  props: ['modelValue'],
  template: `<div>
    <slot name="activator" :attrs="{ onClick: () => $emit('update:modelValue', true) }" />
    <div v-if="modelValue"><slot /></div>
  </div>`,
});

describe('dataIssueCardActions', () => {
  beforeEach(() => {
    set(matchingAllowed, true);
  });
  it('should not let the dismiss click reach the card behind it', async () => {
    const parentClick = vi.fn<() => void>();
    const Host = defineComponent({
      components: { DataIssueCardActions },
      setup: () => ({ issue: createIssue(IssueState.OPEN), parentClick }),
      template: '<div @click="parentClick"><DataIssueCardActions :issue="issue" /></div>',
    });
    const wrapper = mount(Host, { global: { stubs: { RuiMenu } } });

    await wrapper.find('[data-testid=data-issues-panel-dismiss]').trigger('click');

    expect(wrapper.find('[data-testid=inline-confirm]').exists()).toBe(true);
    expect(parentClick).not.toHaveBeenCalled();
  });

  it('should ask about dismissing in the warning tone, since nothing is deleted', () => {
    const wrapper = mount(DataIssueCardActions, { global: { stubs: { RuiMenu } }, props: { issue: createIssue(IssueState.OPEN) } });

    const question = wrapper.findComponent(ConfirmPopover).props('question');
    expect(question.confirmLabel).toBe('data_issues.action.dismiss.label');
    expect(question.tone).not.toBe('error');
  });

  it('should emit dismiss only once the question is confirmed', async () => {
    const issue = createIssue(IssueState.OPEN);
    const wrapper = mount(DataIssueCardActions, { global: { stubs: { RuiMenu } }, props: { issue } });

    await wrapper.find('[data-testid=data-issues-panel-dismiss]').trigger('click');
    expect(wrapper.emitted('dismiss')).toBeUndefined();

    await wrapper.find('[data-testid=inline-confirm-accept]').trigger('click');
    expect(wrapper.emitted('dismiss')).toEqual([[issue]]);
  });

  it('should keep retry visible but disabled while remediation is running', () => {
    const wrapper = mount(DataIssueCardActions, {
      props: { issue: createIssue(IssueState.AUTO_REMEDIATING) },
    });

    const retry = wrapper.find('[data-testid=data-issues-panel-retry]');
    expect(retry.exists()).toBe(true);
    expect(retry.attributes('disabled')).toBeDefined();
  });

  it('should show reopen only for terminal issues and emit reopen on click', async () => {
    const openWrapper = mount(DataIssueCardActions, { props: { issue: createIssue(IssueState.OPEN) } });
    expect(openWrapper.find('[data-testid=data-issues-panel-reopen]').exists()).toBe(false);

    const resolvedIssue = createIssue(IssueState.RESOLVED);
    const resolvedWrapper = mount(DataIssueCardActions, { props: { issue: resolvedIssue } });
    await resolvedWrapper.find('[data-testid=data-issues-panel-reopen]').trigger('click');

    expect(resolvedWrapper.emitted('reopen')).toStrictEqual([[resolvedIssue]]);
  });

  it('should disable retry for unmatched_exchange_transfer when non-premium while keeping rebasing_token retryable', async () => {
    set(matchingAllowed, false);

    const unmatchedIssue = createIssue(IssueState.OPEN, IssueKind.UNMATCHED_EXCHANGE_TRANSFER);
    const unmatchedWrapper = mount(DataIssueCardActions, {
      props: { issue: unmatchedIssue },
    });
    const unmatchedRetry = unmatchedWrapper.get('[data-testid=data-issues-panel-retry]');
    expect(unmatchedRetry.attributes('disabled')).toBeDefined();
    await unmatchedRetry.trigger('click');
    expect(unmatchedWrapper.emitted('retry')).toBeUndefined();

    const unmatchedRetryTooltip = unmatchedWrapper.findAllComponents(RuiTooltip)
      .find(tooltip => tooltip.find('[data-testid=data-issues-panel-retry]').exists());
    await unmatchedRetryTooltip?.trigger('mouseover');
    expect(unmatchedRetryTooltip?.text()).toContain('data_issues.inline_actions.premium_required');

    const rebasingIssue = createIssue(IssueState.OPEN, IssueKind.REBASING_TOKEN);
    const rebasingWrapper = mount(DataIssueCardActions, {
      props: { issue: rebasingIssue },
    });
    const rebasingRetry = rebasingWrapper.get('[data-testid=data-issues-panel-retry]');
    expect(rebasingRetry.attributes('disabled')).toBeUndefined();
    await rebasingRetry.trigger('click');
    expect(rebasingWrapper.emitted('retry')).toStrictEqual([[rebasingIssue]]);

    const rebasingRetryTooltip = rebasingWrapper.findAllComponents(RuiTooltip)
      .find(tooltip => tooltip.find('[data-testid=data-issues-panel-retry]').exists());
    await rebasingRetryTooltip?.trigger('mouseover');
    expect(rebasingRetryTooltip?.text()).toContain('data_issues.action.retry.label');
  });

  it('should emit retry for unmatched_exchange_transfer when premium matching is allowed', async () => {
    const issue = createIssue(IssueState.OPEN, IssueKind.UNMATCHED_EXCHANGE_TRANSFER);
    const wrapper = mount(DataIssueCardActions, {
      props: { issue },
    });

    const retry = wrapper.get('[data-testid=data-issues-panel-retry]');
    expect(retry.attributes('disabled')).toBeUndefined();
    await retry.trigger('click');
    expect(wrapper.emitted('retry')).toStrictEqual([[issue]]);
  });
});
