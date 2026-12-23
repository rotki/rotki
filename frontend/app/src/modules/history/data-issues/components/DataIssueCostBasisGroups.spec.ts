import type { MissingCostBasisGroup, MissingCostBasisSummary } from '@/modules/history/data-issues/schemas';
import { createTestingPinia } from '@pinia/testing';
import { bigNumberify } from '@rotki/common';
import { I18nTStub } from '@test/stubs/I18nT';
import { mount } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import DataIssueCostBasisGroups from '@/modules/history/data-issues/components/DataIssueCostBasisGroups.vue';

function makeGroup(index: number, overrides: Partial<MissingCostBasisGroup> = {}): MissingCostBasisGroup {
  return {
    asset: `TOKEN${index}`,
    balanceMismatch: null,
    balanceStop: null,
    firstShortfall: {
      eventIdentifier: 1000 + index,
      issueId: 200 + index,
      timestamp: 1_750_000_000_000 + index * 1000,
      uncoveredAmount: bigNumberify('1'),
    },
    location: 'gnosis',
    locationLabel: `0x000000000000000000000000000000000000000${index}`,
    matchingIssuesCount: 10 - index,
    protocol: null,
    ...overrides,
  };
}

function mountGroups(summary: MissingCostBasisSummary, props: Record<string, unknown> = {}): ReturnType<typeof mount> {
  return mount(DataIssueCostBasisGroups, {
    global: {
      plugins: [createTestingPinia({ createSpy: vi.fn })],
      stubs: {
        AssetDetails: { props: ['asset'], template: '<span>{{ asset }}</span>' },
        CounterpartyDisplay: { props: ['counterparty'], template: '<span>{{ counterparty }}</span>' },
        DateDisplay: { props: ['timestamp'], template: '<span>{{ timestamp }}</span>' },
        HistoryEventAccount: { props: ['locationLabel'], template: '<span>{{ locationLabel }}</span>' },
        I18nT: I18nTStub,
        LocationDisplay: { props: ['identifier'], template: '<span>{{ identifier }}</span>' },
        ValueDisplay: { props: ['value'], template: '<span>{{ value }}</span>' },
      },
    },
    props: {
      defaultExpanded: true,
      summary,
      ...props,
    },
  });
}

describe('dataIssueCostBasisGroups', () => {
  it('should show five groups initially and reveal the rest on Show more', async () => {
    const groups = Array.from({ length: 7 }, (_, i) => makeGroup(i + 1));
    const wrapper = mountGroups({ groups, groupsCount: 7 });

    expect(wrapper.findAll('[data-testid="data-issue-cost-basis-group"]')).toHaveLength(5);
    await wrapper.get('[data-testid="data-issue-cost-basis-groups-more"]').trigger('click');
    expect(wrapper.findAll('[data-testid="data-issue-cost-basis-group"]')).toHaveLength(7);
  });

  it('should emit open-issue with the blocking negative balance id and flag outside-report stops', async () => {
    const group = makeGroup(1, {
      asset: 'XDAI',
      balanceStop: {
        appliesToFirstShortfall: true,
        eventIdentifier: 260543,
        groupIdentifier: '1000xstop',
        issueId: 99,
        negativeAmount: bigNumberify('-1.47'),
        timestamp: 1_726_921_510_000,
      },
      matchingIssuesCount: 184,
    });
    const wrapper = mountGroups(
      { groups: [group], groupsCount: 1 },
      { reportFromTimestamp: 1_767_225_600 },
    );

    expect(wrapper.find('[data-testid="data-issue-cost-basis-outside-report"]').exists()).toBe(true);
    await wrapper.get('[data-testid="data-issue-cost-basis-group-action"]').trigger('click');
    expect(wrapper.emitted('open-issue')).toEqual([[{ issueId: 99, sourceId: group.firstShortfall.issueId }]]);
  });

  it('should show an earlier shortfall and its report warning before the mismatch evidence', async () => {
    const group = makeGroup(1, {
      balanceMismatch: { issueId: 55, observedAt: 1_780_000_000_000 },
    });
    const wrapper = mountGroups(
      { groups: [group], groupsCount: 1 },
      { reportFromTimestamp: 1_767_225_600 },
    );

    const row = wrapper.get('[data-testid="data-issue-cost-basis-group"]');
    expect(row.text()).toContain(String(group.firstShortfall.timestamp));
    expect(row.get('[data-testid="data-issue-cost-basis-outside-report"]').text()).toBe('data_issues.cost_basis.outside_report');
    expect(row.text()).toContain('1780000000000');
    await row.get('[data-testid="data-issue-cost-basis-group-action"]').trigger('click');
    expect(wrapper.emitted('open-issue')).toEqual([[{ issueId: group.firstShortfall.issueId }]]);
  });

  it('should fall back to open-event when the balance stop issue was dismissed', async () => {
    const group = makeGroup(1, {
      asset: 'XDAI',
      balanceStop: {
        appliesToFirstShortfall: true,
        eventIdentifier: 260543,
        groupIdentifier: '1000xstop',
        issueId: null,
        negativeAmount: bigNumberify('-1.47'),
        timestamp: 1_726_921_510_000,
      },
    });
    const wrapper = mountGroups({ groups: [group], groupsCount: 1 });

    await wrapper.get('[data-testid="data-issue-cost-basis-group-action"]').trigger('click');
    expect(wrapper.emitted('open-issue')).toBeUndefined();
    expect(wrapper.emitted('open-event')?.[0]?.[0]).toMatchObject({
      name: '/history/events/',
      query: { targetGroupIdentifier: '1000xstop' },
    });
  });

  it('should open the first shortfall when both the stop issue and its event are gone', async () => {
    const group = makeGroup(1, {
      balanceStop: {
        appliesToFirstShortfall: true,
        eventIdentifier: 260543,
        groupIdentifier: null,
        issueId: null,
        negativeAmount: bigNumberify('-1.47'),
        timestamp: 1_726_921_510_000,
      },
    });
    const wrapper = mountGroups({ groups: [group], groupsCount: 1 });
    const action = wrapper.get('[data-testid="data-issue-cost-basis-group-action"]');
    expect(action.text()).toBe('data_issues.cost_basis.review_first_shortfall');
    await action.trigger('click');
    expect(wrapper.emitted('open-issue')).toEqual([[{ issueId: group.firstShortfall.issueId }]]);
  });

  it('should collapse and expand the queue via the toggle button', async () => {
    const wrapper = mountGroups({ groups: [makeGroup(1)], groupsCount: 1 }, { defaultExpanded: false });
    expect(wrapper.findAll('[data-testid="data-issue-cost-basis-group"]')).toHaveLength(0);

    await wrapper.get('[data-testid="data-issue-cost-basis-groups-toggle"]').trigger('click');
    expect(wrapper.findAll('[data-testid="data-issue-cost-basis-group"]')).toHaveLength(1);
  });
});
