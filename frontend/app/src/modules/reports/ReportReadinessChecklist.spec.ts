import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { IssueGroup } from '@/modules/reports/use-report-readiness';
import { mount } from '@vue/test-utils';
import { createPinia } from 'pinia';
import { describe, expect, it, vi } from 'vitest';
import { defineComponent, h } from 'vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import ReportReadinessChecklist from '@/modules/reports/ReportReadinessChecklist.vue';
import { createRuiPlugin } from '@/plugins/rui';

const RouterLinkStub = defineComponent({
  name: 'RouterLink',
  props: {
    custom: Boolean,
    to: { required: true, type: [String, Object] },
  },
  setup(props, { slots }): () => unknown {
    return () => {
      const serialized = JSON.stringify(props.to);
      if (props.custom)
        return slots.default?.({ href: serialized, navigate: vi.fn() });
      return h('a', { 'data-to': serialized }, slots.default?.());
    };
  },
});

function createIssue(overrides: Partial<DataIssue> = {}): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: 10,
    groupIdentifier: 'grp-1',
    id: 1,
    kind: IssueKind.MISSING_PRICE,
    location: 'ethereum',
    locationLabel: null,
    payload: { amount: '1', direction: 'spend', eventIdentifier: 10, groupIdentifier: 'grp-1', toAsset: 'USD' },
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    tsEnd: 1710000000000,
    tsStart: 1710000000000,
    ...overrides,
  };
}

describe('reportReadinessChecklist', () => {
  it('should render one group per IssueKind with period-bound View all link and forward inline actions', async () => {
    const issue = createIssue({ id: 7, kind: IssueKind.MISSING_PRICE });
    const groups: IssueGroup[] = [
      { issues: [issue], kind: IssueKind.MISSING_PRICE, totalCount: 3 },
      { issues: [createIssue({ id: 8, kind: IssueKind.MISSING_COST_BASIS })], kind: IssueKind.MISSING_COST_BASIS, totalCount: 1 },
    ];

    const wrapper = mount(ReportReadinessChecklist, {
      global: {
        plugins: [createPinia(), createRuiPlugin({})],
        stubs: {
          AssetDetails: true,
          DataIssueDescription: true,
          DataIssueKindChip: true,
          DateDisplay: true,
          HistoryEventAccount: true,
          LocationDisplay: true,
          RouterLink: RouterLinkStub,
        },
      },
      props: {
        activeRequest: { action: 'set_manual_price', issue },
        busy: true,
        groups,
        toTimestamp: 1710000000,
      },
    });

    const renderedGroups = wrapper.findAll('[data-testid="report-readiness-group"]');
    expect(renderedGroups).toHaveLength(2);
    expect(renderedGroups[0].attributes('data-kind')).toBe(IssueKind.MISSING_PRICE);
    expect(renderedGroups[0].get('[data-testid="report-readiness-group-count"]').text()).toBe('3');
    expect(renderedGroups[0].find('[data-testid="report-readiness-group-truncated"]').exists()).toBe(true);
    expect(renderedGroups[0].get('[data-testid="report-readiness-group-view-all"]').attributes('data-to')).toBe(JSON.stringify({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: { kind: IssueKind.MISSING_PRICE, toTimestamp: '1710000000' },
    }));
    expect(renderedGroups[1].find('[data-testid="report-readiness-group-truncated"]').exists()).toBe(false);

    expect(renderedGroups[0].get('[data-testid="data-issue-inline-set_manual_price"]').attributes('disabled')).toBeDefined();

    await wrapper.setProps({ activeRequest: undefined, busy: false });
    await wrapper.get('[data-testid="data-issue-inline-set_manual_price"]').trigger('click');
    expect(wrapper.emitted('action')?.[0]).toStrictEqual([{ action: 'set_manual_price', issue }]);
  });

  it('should render flush list styling without duplicate row borders and single-stop anchor links', () => {
    const issue = createIssue({ id: 7, kind: IssueKind.MISSING_PRICE });
    const wrapper = mount(ReportReadinessChecklist, {
      global: {
        plugins: [createPinia(), createRuiPlugin({})],
        stubs: {
          AssetDetails: true,
          DataIssueDescription: true,
          DataIssueKindChip: true,
          DateDisplay: true,
          HistoryEventAccount: true,
          LocationDisplay: true,
          RouterLink: RouterLinkStub,
        },
      },
      props: {
        groups: [{ issues: [issue], kind: IssueKind.MISSING_PRICE, totalCount: 1 }],
      },
    });

    const group = wrapper.get('[data-testid="report-readiness-group"]');
    expect(group.get('ul').classes()).toContain('pl-0');
    const row = group.get('[data-testid="report-readiness-issue-row"]');
    expect(row.classes()).not.toContain('border-t');

    const detailLink = row.get('[data-testid="report-readiness-open-detail"]');
    expect(detailLink.element.tagName).toBe('A');
    expect(detailLink.find('button').exists()).toBe(false);
    expect(detailLink.attributes('href')).toBe(JSON.stringify({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: { issue: '7' },
    }));
  });

  it('should render a truncation footer with a kind-filtered link for omitted 0-row groups', () => {
    const groups: IssueGroup[] = [
      { issues: [], kind: IssueKind.MISSING_COST_BASIS, totalCount: 5 },
    ];

    const wrapper = mount(ReportReadinessChecklist, {
      global: {
        plugins: [createPinia(), createRuiPlugin({})],
        stubs: {
          DataIssueKindChip: true,
          RouterLink: RouterLinkStub,
        },
      },
      props: { groups },
    });

    const group = wrapper.get('[data-testid="report-readiness-group"]');
    expect(group.find('ul').exists()).toBe(false);
    expect(group.get('[data-testid="report-readiness-group-count"]').text()).toBe('5');
    expect(group.get('[data-testid="report-readiness-group-truncated"]').text()).toContain('profit_loss_report.readiness.showing_of_total');
    expect(group.get('[data-testid="report-readiness-group-view-all"]').attributes('data-to')).toBe(JSON.stringify({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: { kind: IssueKind.MISSING_COST_BASIS },
    }));
  });

  it('should show an error strip with retry when loading issues failed', async () => {
    const wrapper = mount(ReportReadinessChecklist, {
      global: { plugins: [createRuiPlugin({})] },
      props: { error: new Error('boom'), groups: [] },
    });

    await wrapper.get('[data-testid="failure-strip-retry"]').trigger('click');
    expect(wrapper.emitted('retry')).toHaveLength(1);
  });
});
