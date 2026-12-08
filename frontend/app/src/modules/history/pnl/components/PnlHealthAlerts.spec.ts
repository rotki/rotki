import type { PnlHealth } from '@/modules/history/pnl/types';
import { RuiAlertStub } from '@test/stubs/RuiAlert';
import { mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { assert, describe, expect, it } from 'vitest';
import { defineComponent } from 'vue';
import { IssueKind } from '@/modules/history/data-issues/constants';
import PnlHealthAlerts from '@/modules/history/pnl/components/PnlHealthAlerts.vue';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const RuiButtonStub = defineComponent({
  inheritAttrs: false,
  name: 'RuiButton',
  props: {
    loading: { default: false, type: Boolean },
  },
  template: '<button v-bind="$attrs" :data-loading="String(loading)"><slot /></button>',
});

function makeHealth(overrides: Partial<PnlHealth> = {}): PnlHealth {
  return {
    openDataIssues: { byKind: {}, total: 0 },
    stale: false,
    unprocessedFromTs: null,
    ...overrides,
  };
}

describe('pnl health alerts', () => {
  function mountAlerts(props: {
    fromTimestamp?: number;
    health: PnlHealth;
    numUnpricedEvents: number;
    processingFailure?: string;
    processingState?: ProcessingState;
    toTimestamp?: number;
  }): VueWrapper {
    return mount(PnlHealthAlerts, {
      global: {
        stubs: {
          RouterLink: RouterLinkStub,
          RuiAlert: RuiAlertStub,
          RuiButton: RuiButtonStub,
        },
      },
      props: {
        processingState: ProcessingState.IDLE,
        ...props,
      },
    });
  }

  it('should render nothing when cost basis is fresh and inputs are complete', () => {
    const wrapper = mountAlerts({
      health: makeHealth(),
      numUnpricedEvents: 0,
    });

    expect(wrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(false);
  });

  it('should show stale warning alongside incomplete inputs and processing states', async () => {
    const failed = mountAlerts({
      health: makeHealth({
        openDataIssues: { byKind: { negative_balance: 1 }, total: 1 },
        stale: true,
        unprocessedFromTs: 1700000000000,
      }),
      numUnpricedEvents: 2,
      processingFailure: 'Worker crashed',
      processingState: ProcessingState.FAILED,
    });

    expect(failed.find('[data-testid="pnl-stale-alert"]').exists()).toBe(true);
    expect(failed.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(true);
    expect(failed.find('[data-testid="pnl-unpriced-row"]').exists()).toBe(true);
    expect(failed.find('[data-testid="pnl-data-issues-row"]').exists()).toBe(true);
    expect(failed.get('[data-testid="pnl-process-failed"]').text()).toContain('history.pnl.health.process_failed');
    expect(failed.get('[data-testid="pnl-process-failed"]').text()).toContain('Worker crashed');

    await failed.get('[data-testid="pnl-process-now"]').trigger('click');
    expect(failed.emitted('process-now')).toHaveLength(1);

    const notStarted = mountAlerts({
      health: makeHealth({ stale: true }),
      numUnpricedEvents: 0,
      processingState: ProcessingState.NOT_STARTED,
    });
    expect(notStarted.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(false);
    expect(notStarted.get('[data-testid="pnl-process-not-started"]').text()).toContain('history.pnl.health.process_not_started');

    const running = mountAlerts({
      health: makeHealth({ stale: true }),
      numUnpricedEvents: 0,
      processingState: ProcessingState.RUNNING,
    });
    expect(running.get('[data-testid="pnl-process-now"]').attributes('data-loading')).toBe('true');
  });

  it('should route data issues without fromTimestamp and fall back to events when no missing_price issue is open', () => {
    const wrapper = mountAlerts({
      fromTimestamp: 1735689600,
      health: makeHealth({
        openDataIssues: {
          byKind: { custom_issue_type: 1, negative_balance: 1, rebasing_token: 0, unmatched_bridge: 2 },
          total: 4,
        },
      }),
      numUnpricedEvents: 4,
      toTimestamp: 1767225599,
    });

    expect(wrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="pnl-unpriced-row"]').exists()).toBe(true);

    const issuesText = wrapper.get('[data-testid="pnl-data-issues-row"]').text();
    expect(issuesText).toContain('1 Custom issue type');
    expect(issuesText).toContain('1 data_issues.kind.negative_balance');
    expect(issuesText).toContain('2 data_issues.kind.unmatched_bridge');
    expect(issuesText).not.toContain('rebasing_token');

    const links = wrapper.findAllComponents(RouterLinkStub);
    const unpricedLink = links.find(link => link.attributes('data-testid') === 'pnl-unpriced-link');
    assert(unpricedLink);
    expect(unpricedLink.props('to')).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: '1735689600',
        overlay: 'cost_basis',
        toTimestamp: '1767225599',
      },
    });

    const issuesLink = links.find(link => link.attributes('data-testid') === 'pnl-data-issues-link');
    assert(issuesLink);
    expect(issuesLink.props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        toTimestamp: '1767225599',
      },
    });
  });

  it('should route unpriced events to missing_price data issues when open missing_price issues exist', () => {
    const bounded = mountAlerts({
      fromTimestamp: 1735689600,
      health: makeHealth({
        openDataIssues: {
          byKind: { [IssueKind.MISSING_PRICE]: 2, [IssueKind.NEGATIVE_BALANCE]: 1 },
          total: 3,
        },
      }),
      numUnpricedEvents: 2,
      toTimestamp: 1767225599,
    });

    const links = bounded.findAllComponents(RouterLinkStub);
    const unpricedLink = links.find(link => link.attributes('data-testid') === 'pnl-unpriced-link');
    assert(unpricedLink);
    expect(unpricedLink.props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        kind: IssueKind.MISSING_PRICE,
        toTimestamp: '1767225599',
      },
    });

    const unbounded = mountAlerts({
      fromTimestamp: 1735689600,
      health: makeHealth({
        openDataIssues: {
          byKind: { [IssueKind.MISSING_PRICE]: 1 },
          total: 1,
        },
      }),
      numUnpricedEvents: 1,
    });
    const unboundedUnpriced = unbounded.findAllComponents(RouterLinkStub)
      .find(link => link.attributes('data-testid') === 'pnl-unpriced-link');
    assert(unboundedUnpriced);
    expect(unboundedUnpriced.props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        kind: IssueKind.MISSING_PRICE,
      },
    });
  });

  it('should omit query params from the data issues route whenever toTimestamp is unset', () => {
    const allTime = mountAlerts({
      health: makeHealth({
        openDataIssues: { byKind: { negative_balance: 1 }, total: 1 },
      }),
      numUnpricedEvents: 0,
    });
    expect(allTime.getComponent(RouterLinkStub).props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
    });

    const startOnly = mountAlerts({
      fromTimestamp: 1735689600,
      health: makeHealth({
        openDataIssues: { byKind: { negative_balance: 1 }, total: 1 },
      }),
      numUnpricedEvents: 0,
    });
    expect(startOnly.getComponent(RouterLinkStub).props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
    });
  });

  it('should surface standalone processing failure and not-started feedback when cost basis is not stale', () => {
    const notStarted = mountAlerts({
      health: makeHealth({ stale: false }),
      numUnpricedEvents: 0,
      processingState: ProcessingState.NOT_STARTED,
    });
    expect(notStarted.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(notStarted.get('[data-testid="pnl-processing-status-alert"]').text()).toContain('history.pnl.health.process_not_started');

    const failed = mountAlerts({
      health: makeHealth({ stale: false }),
      numUnpricedEvents: 0,
      processingFailure: 'Database locked',
      processingState: ProcessingState.FAILED,
    });
    expect(failed.get('[data-testid="pnl-processing-status-alert"]').text()).toContain('history.pnl.health.process_failed');
    expect(failed.get('[data-testid="pnl-processing-status-alert"]').text()).toContain('Database locked');
  });
});
