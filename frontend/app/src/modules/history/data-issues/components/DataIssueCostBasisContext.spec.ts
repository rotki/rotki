import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { createTestingPinia } from '@pinia/testing';
import { bigNumberify } from '@rotki/common';
import { mount } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import DataIssueCostBasisContext from '@/modules/history/data-issues/components/DataIssueCostBasisContext.vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';

function makeIssue(overrides: Partial<DataIssue> = {}): DataIssue {
  return {
    asset: 'XDAI',
    autoRemediationAttempts: [],
    createdAt: 1_788_958_865_000,
    eventIdentifier: 235899,
    groupIdentifier: '1000xacd8',
    id: 5259,
    kind: IssueKind.MISSING_COST_BASIS,
    location: 'gnosis',
    locationLabel: '0xc37b40ABdB939635068d3c5f13E7faF686F03B65',
    payload: {},
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    tsEnd: 1_788_958_865_000,
    tsStart: 1_788_958_865_000,
    ...overrides,
  };
}

function mountContext(issue: DataIssue): ReturnType<typeof mount> {
  return mount(DataIssueCostBasisContext, {
    global: {
      plugins: [createTestingPinia({ createSpy: vi.fn })],
      stubs: {
        DateDisplay: { props: ['timestamp'], template: '<span>{{ timestamp }}</span>' },
        ValueDisplay: { props: ['value'], template: '<span>{{ value }}</span>' },
      },
    },
    props: { issue },
  });
}

describe('dataIssueCostBasisContext', () => {
  it('should render the negative-balance stop alert and emit open-issue for its issue id', async () => {
    const issue = makeIssue({
      missingCostBasisContext: {
        balanceMismatch: null,
        balanceStop: {
          appliesToFirstShortfall: true,
          eventIdentifier: 260543,
          groupIdentifier: '1000xstop',
          issueId: 400,
          negativeAmount: bigNumberify('-1.47'),
          timestamp: 1_726_921_510_000,
        },
        firstShortfall: {
          eventIdentifier: 260544,
          issueId: 401,
          timestamp: 1_726_921_511_000,
          uncoveredAmount: bigNumberify('1.47'),
        },
        openIssuesCount: 184,
      },
    });
    const wrapper = mountContext(issue);

    expect(wrapper.find('[data-testid="data-issue-cost-basis-stop-callout"]').exists()).toBe(true);
    await wrapper.get('[data-testid="data-issue-cost-basis-review-stop"]').trigger('click');
    expect(wrapper.emitted('open-issue')).toEqual([[400]]);
  });

  it('should render the earlier-shortfall callout when no balance stop exists', async () => {
    const issue = makeIssue({
      missingCostBasisContext: {
        balanceMismatch: null,
        balanceStop: null,
        firstShortfall: {
          eventIdentifier: 100,
          issueId: 401,
          timestamp: 1_750_000_000_000,
          uncoveredAmount: bigNumberify('1.2'),
        },
        openIssuesCount: 15,
      },
    });
    const wrapper = mountContext(issue);

    expect(wrapper.find('[data-testid="data-issue-cost-basis-shortfall-callout"]').exists()).toBe(true);
    await wrapper.get('[data-testid="data-issue-cost-basis-review-first"]').trigger('click');
    expect(wrapper.emitted('open-issue')).toEqual([[401]]);
  });

  it('should explain a deleted stop and still link to the earlier shortfall', async () => {
    const wrapper = mountContext(makeIssue({
      missingCostBasisContext: {
        balanceMismatch: null,
        balanceStop: {
          appliesToFirstShortfall: true,
          eventIdentifier: 99,
          groupIdentifier: null,
          issueId: null,
          negativeAmount: bigNumberify('-1'),
          timestamp: 1_700_000_000_000,
        },
        firstShortfall: { eventIdentifier: 100, issueId: 401, timestamp: 1_750_000_000_000, uncoveredAmount: null },
        openIssuesCount: 2,
      },
    }));

    expect(wrapper.text()).toContain('data_issues.cost_basis.balance_stop_deleted');
    await wrapper.get('[data-testid="data-issue-cost-basis-review-first"]').trigger('click');
    expect(wrapper.emitted('open-issue')).toEqual([[401]]);
  });

  it('should render a self note when viewing the earliest shortfall of a multi-issue bucket', () => {
    const issue = makeIssue({
      id: 401,
      missingCostBasisContext: {
        balanceMismatch: null,
        balanceStop: null,
        firstShortfall: {
          eventIdentifier: 100,
          issueId: 401,
          timestamp: 1_750_000_000_000,
          uncoveredAmount: bigNumberify('1.2'),
        },
        openIssuesCount: 15,
      },
    });
    const wrapper = mountContext(issue);

    expect(wrapper.find('[data-testid="data-issue-cost-basis-self-note"]').exists()).toBe(true);
  });
});
