import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { mount } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import DataIssueDetailFooter from '@/modules/history/data-issues/components/DataIssueDetailFooter.vue';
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
    eventIdentifier: null,
    groupIdentifier: null,
    id: 12,
    kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
    location: 'binance',
    locationLabel: null,
    payload: {},
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    tsEnd: 1710000000,
    tsStart: 1710000000,
    ...overrides,
  };
}

describe('dataIssueDetailFooter', () => {
  beforeEach(() => {
    set(matchingAllowed, true);
  });

  it('should omit the duplicate footer retry button for unmatched_exchange_transfer since inline Auto-match handles it', () => {
    const wrapper = mount(DataIssueDetailFooter, {
      global: { plugins: [createRuiPlugin({})] },
      props: { issue: createIssue({ kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER }) },
    });

    expect(wrapper.find('[data-testid="data-issue-detail-retry"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="data-issue-detail-dismiss"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="data-issue-detail-resolve"]').exists()).toBe(true);
  });

  it('should keep retry enabled for rebasing_token issues even without premium', async () => {
    set(matchingAllowed, false);
    const wrapper = mount(DataIssueDetailFooter, {
      global: { plugins: [createRuiPlugin({})] },
      props: { issue: createIssue({ id: 25, kind: IssueKind.REBASING_TOKEN }) },
    });

    const retry = wrapper.get('[data-testid="data-issue-detail-retry"]');
    expect(retry.attributes('disabled')).toBeUndefined();
    await retry.trigger('click');
    expect(wrapper.emitted('retry')).toStrictEqual([[25]]);
  });

  it.each([IssueState.RESOLVED, IssueState.DISMISSED])('should hide Dismiss and Resolve manually when issue state is %s, leaving only Reopen', async (state) => {
    const wrapper = mount(DataIssueDetailFooter, {
      global: { plugins: [createRuiPlugin({})] },
      props: { issue: createIssue({ id: 31, kind: IssueKind.MISSING_PRICE, state }) },
    });

    expect(wrapper.find('[data-testid="data-issue-detail-dismiss"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="data-issue-detail-resolve"]').exists()).toBe(false);
    const reopen = wrapper.get('[data-testid="data-issue-detail-reopen"]');
    await reopen.trigger('click');
    expect(wrapper.emitted('reopen')).toStrictEqual([[31]]);
  });
});
