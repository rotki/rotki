import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { RuiTooltip } from '@rotki/ui-library';
import { mount } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import DataIssueInlineActions from '@/modules/history/data-issues/components/DataIssueInlineActions.vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import { createRuiPlugin } from '@/plugins/rui';

const { matchingAllowed } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return { matchingAllowed: ref<boolean>(true) };
});

vi.mock('@/modules/premium/use-feature-access', () => ({
  PremiumFeature: { ASSET_MOVEMENT_MATCHING: 'asset_movement_matching' },
  useFeatureAccess: (): { allowed: typeof matchingAllowed } => ({ allowed: matchingAllowed }),
}));

function createIssue(overrides: Partial<DataIssue> = {}): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: 42,
    groupIdentifier: 'grp-1',
    id: 1,
    kind: IssueKind.MISSING_PRICE,
    location: 'ethereum',
    locationLabel: null,
    payload: {},
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    tsEnd: 1710000000000,
    tsStart: 1710000000000,
    ...overrides,
  };
}

describe('dataIssueInlineActions', () => {
  beforeEach(() => {
    set(matchingAllowed, true);
  });

  it('should render price, ignore asset, and ignore event buttons for missing_price and emit on click', async () => {
    const issue = createIssue({ kind: IssueKind.MISSING_PRICE });
    const wrapper = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: { issue },
    });

    expect(wrapper.find('[data-testid="data-issue-inline-set_manual_price"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="data-issue-inline-ignore_asset"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="data-issue-inline-ignore_group"]').exists()).toBe(true);

    await wrapper.find('[data-testid="data-issue-inline-set_manual_price"]').trigger('click');
    expect(wrapper.emitted('action')?.[0]).toStrictEqual([{ action: 'set_manual_price', issue }]);
  });

  it('should render add acquisition, match transfer, and confirm zero basis for missing_cost_basis', async () => {
    const issue = createIssue({ kind: IssueKind.MISSING_COST_BASIS });
    const wrapper = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: { issue },
    });

    await wrapper.find('[data-testid="data-issue-inline-confirm_zero_basis"]').trigger('click');
    expect(wrapper.emitted('action')?.[0]).toStrictEqual([{ action: 'confirm_zero_basis', issue }]);
    expect(wrapper.find('[data-testid="data-issue-inline-add_acquisition"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="data-issue-inline-match_transfer"]').exists()).toBe(true);
  });

  it('should offer the price correction without ignoring a different accounting asset', async () => {
    const issue = createIssue({ asset: 'GLM', priceAsset: 'GNT' });
    const wrapper = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: { issue },
    });

    expect(wrapper.find('[data-testid="data-issue-inline-ignore_asset"]').exists()).toBe(false);
    await wrapper.get('[data-testid="data-issue-inline-set_manual_price"]').trigger('click');
    expect(wrapper.emitted('action')?.[0]).toStrictEqual([{ action: 'set_manual_price', issue }]);
  });

  it('should show unignore_asset on incomplete_swap only when reason is ignored_asset', () => {
    const ignoredAssetWrapper = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: {
        issue: createIssue({
          kind: IssueKind.INCOMPLETE_SWAP,
          payload: {
            eventIdentifier: 1,
            eventIdentifiers: [1],
            excludedAssets: ['SPAM'],
            groupIdentifier: 'grp-1',
            missingOrExcludedReason: 'ignored_asset',
            presentLegs: [],
          },
        }),
      },
    });
    expect(ignoredAssetWrapper.find('[data-testid="data-issue-inline-unignore_asset"]').exists()).toBe(true);

    const missingLegWrapper = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: {
        issue: createIssue({
          kind: IssueKind.INCOMPLETE_SWAP,
          payload: {
            eventIdentifier: 1,
            eventIdentifiers: [1],
            excludedAssets: [],
            groupIdentifier: 'grp-1',
            missingOrExcludedReason: 'missing_counterpart_leg',
            presentLegs: [],
          },
        }),
      },
    });
    expect(missingLegWrapper.find('[data-testid="data-issue-inline-unignore_asset"]').exists()).toBe(false);
    expect(missingLegWrapper.find('[data-testid="data-issue-inline-dismiss_as_standalone"]').exists()).toBe(true);
  });

  it('should render auto-match, match transfer, and mark external for unmatched_exchange_transfer', () => {
    const wrapper = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: { issue: createIssue({ kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER }) },
    });

    expect(wrapper.find('[data-testid="data-issue-inline-auto_match_exchange_transfer"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="data-issue-inline-match_transfer"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="data-issue-inline-resolve_as_external"]').exists()).toBe(true);
  });

  it('should render nothing for terminal issues', () => {
    const wrapper = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: { issue: createIssue({ kind: IssueKind.MISSING_PRICE, state: IssueState.RESOLVED }) },
    });

    expect(wrapper.find('[data-testid="data-issue-inline-actions"]').exists()).toBe(false);
  });

  it('should disable auto_match_exchange_transfer, match_transfer, and resolve_as_external for non-premium users with premium tooltip', async () => {
    set(matchingAllowed, false);
    const wrapper = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: { issue: createIssue({ kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER }) },
    });

    for (const action of ['auto_match_exchange_transfer', 'match_transfer', 'resolve_as_external']) {
      const button = wrapper.get(`[data-testid="data-issue-inline-${action}"]`);
      expect(button.attributes('disabled')).toBeDefined();
      await button.trigger('click');
    }

    expect(wrapper.emitted('action')).toBeUndefined();

    const tooltips = wrapper.findAllComponents(RuiTooltip);
    expect(tooltips).toHaveLength(3);
    for (const tooltip of tooltips) {
      expect(tooltip.attributes('disabled')).toBe('false');
      await tooltip.trigger('mouseover');
      expect(tooltip.text()).toContain('data_issues.inline_actions.premium_required');
    }
  });

  it('should gate match_transfer on missing_cost_basis for non-premium users while keeping other actions enabled', async () => {
    set(matchingAllowed, false);
    const wrapper = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: { issue: createIssue({ kind: IssueKind.MISSING_COST_BASIS }) },
    });

    expect(wrapper.get('[data-testid="data-issue-inline-add_acquisition"]').attributes('disabled')).toBeUndefined();
    const matchButton = wrapper.get('[data-testid="data-issue-inline-match_transfer"]');
    expect(matchButton.attributes('disabled')).toBeDefined();
    await matchButton.trigger('click');
    expect(wrapper.emitted('action')).toBeUndefined();

    const tooltips = wrapper.findAllComponents(RuiTooltip);
    expect(tooltips[1]?.attributes('disabled')).toBe('false');
    await tooltips[1]?.trigger('mouseover');
    expect(tooltips[1]?.text()).toContain('data_issues.inline_actions.premium_required');
  });

  it('should show a loading spinner only on the activeAction button while busy', () => {
    const wrapper = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: {
        activeAction: 'ignore_asset',
        busy: true,
        issue: createIssue({ kind: IssueKind.MISSING_PRICE }),
      },
    });

    const buttons = wrapper.findAllComponents({ name: 'RuiButton' });
    const byTestId = new Map(buttons.map(button => [button.attributes('data-testid'), button]));
    expect(byTestId.get('data-issue-inline-ignore_asset')?.props('loading')).toBe(true);
    expect(byTestId.get('data-issue-inline-set_manual_price')?.props('loading')).toBe(false);
    expect(byTestId.get('data-issue-inline-ignore_group')?.props('loading')).toBe(false);
  });

  it('should hide edit_event on incomplete_swap when no eventIdentifier exists on the issue or payload', () => {
    const withoutEventId = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: {
        issue: createIssue({
          eventIdentifier: null,
          kind: IssueKind.INCOMPLETE_SWAP,
          payload: {},
        }),
      },
    });
    expect(withoutEventId.find('[data-testid="data-issue-inline-edit_event"]').exists()).toBe(false);

    const withPayloadEventId = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: {
        issue: createIssue({
          eventIdentifier: null,
          kind: IssueKind.INCOMPLETE_SWAP,
          payload: {
            eventIdentifier: 77,
            eventIdentifiers: [77],
            excludedAssets: [],
            groupIdentifier: 'grp-1',
            missingOrExcludedReason: 'missing_counterpart_leg',
            presentLegs: [],
          },
        }),
      },
    });
    expect(withPayloadEventId.find('[data-testid="data-issue-inline-edit_event"]').exists()).toBe(true);
  });

  it('should say beside the buttons that the last action worked, and nothing for an action that opens a dialog', async () => {
    const wrapper = mount(DataIssueInlineActions, {
      global: { plugins: [createRuiPlugin({})] },
      props: { issue: createIssue({ kind: IssueKind.MISSING_PRICE }) },
    });
    expect(wrapper.find('[data-testid="data-issue-inline-success"]').exists()).toBe(false);

    await wrapper.setProps({ succeededAction: 'ignore_asset' });
    const status = wrapper.find('[data-testid="data-issue-inline-success"]');
    expect(status.attributes('role')).toBe('status');
    expect(status.text()).toContain('data_issues.inline_actions.success.ignore_asset');

    await wrapper.setProps({ succeededAction: 'set_manual_price' });
    expect(wrapper.find('[data-testid="data-issue-inline-success"]').exists()).toBe(false);
  });
});
