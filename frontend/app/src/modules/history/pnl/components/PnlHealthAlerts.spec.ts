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
    hasRealizedEvents?: boolean;
    health: PnlHealth;
    numUnpricedEvents: number;
    processingFailure?: string;
    processingState?: ProcessingState;
    toTimestamp?: number;
    unruledEventsCount?: number;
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
    expect(running.get('[data-testid="pnl-process-running"]').text()).toContain('history.pnl.health.process_running');
    expect(running.find('[data-testid="pnl-processing-running-alert"]').exists()).toBe(false);
  });

  it('should format unprocessedFromTs and soften stale alert to info when changes occur after the selected period', async () => {
    const unprocessedFromTs = Date.UTC(2026, 0, 15, 10, 0, 0);
    const endOf2025 = Math.floor(Date.UTC(2025, 11, 31, 23, 59, 59) / 1000);
    const endOf2026 = Math.floor(Date.UTC(2026, 11, 31, 23, 59, 59) / 1000);

    const affectingPeriod = mountAlerts({
      health: makeHealth({ stale: true, unprocessedFromTs }),
      numUnpricedEvents: 0,
      toTimestamp: endOf2026,
    });
    const warningAlert = affectingPeriod.get('[data-testid="pnl-stale-alert"]');
    expect(warningAlert.attributes('data-type')).toBe('warning');
    expect(warningAlert.text()).toContain('history.pnl.health.stale_title');
    expect(warningAlert.text()).toContain('history.pnl.health.stale_description_from');
    expect(warningAlert.text()).toContain('Jan 15, 2026 · UTC');

    const afterPeriod = mountAlerts({
      health: makeHealth({ stale: true, unprocessedFromTs }),
      numUnpricedEvents: 0,
      toTimestamp: endOf2025,
    });
    const infoAlert = afterPeriod.get('[data-testid="pnl-stale-alert"]');
    expect(infoAlert.attributes('data-type')).toBe('info');
    expect(infoAlert.text()).toContain('history.pnl.health.stale_after_period_title');
    expect(infoAlert.text()).toContain('history.pnl.health.stale_after_period_description');
    expect(infoAlert.text()).toContain('Jan 15, 2026 · UTC');
    await afterPeriod.get('[data-testid="pnl-process-now"]').trigger('click');
    expect(afterPeriod.emitted('process-now')).toHaveLength(1);

    const unknownDate = mountAlerts({
      health: makeHealth({ stale: true, unprocessedFromTs: null }),
      numUnpricedEvents: 0,
      toTimestamp: endOf2025,
    });
    const fallbackAlert = unknownDate.get('[data-testid="pnl-stale-alert"]');
    expect(fallbackAlert.attributes('data-type')).toBe('warning');
    expect(fallbackAlert.text()).toContain('history.pnl.health.stale_description');
    expect(fallbackAlert.text()).not.toContain('history.pnl.health.stale_description_from');
  });

  it('should treat a zero unprocessedFromTs sentinel as an unknown date', () => {
    const endOf2025 = Math.floor(Date.UTC(2025, 11, 31, 23, 59, 59) / 1000);
    const zeroSentinel = mountAlerts({
      health: makeHealth({ stale: true, unprocessedFromTs: 0 }),
      numUnpricedEvents: 0,
      toTimestamp: endOf2025,
    });

    const alert = zeroSentinel.get('[data-testid="pnl-stale-alert"]');
    expect(alert.attributes('data-type')).toBe('warning');
    expect(alert.text()).toContain('history.pnl.health.stale_title');
    expect(alert.text()).toContain('history.pnl.health.stale_description');
    expect(alert.text()).not.toContain('history.pnl.health.stale_description_from');
    expect(alert.text()).not.toContain('Jan 1, 1970');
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
    expect(unpricedLink.text()).toContain('history.pnl.health.inspect_unpriced');
    expect(unpricedLink.text()).not.toContain('history.pnl.health.review_missing_prices');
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
        kind: ['custom_issue_type', 'negative_balance', 'unmatched_bridge'],
        toTimestamp: '1767225599',
      },
    });
  });

  it('should route unpriced events to missing_price data issues with a dedicated label when open missing_price issues exist', () => {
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
    expect(unpricedLink.text()).toContain('history.pnl.health.review_missing_prices');
    expect(unpricedLink.text()).not.toContain('history.pnl.health.inspect_unpriced');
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
    expect(unboundedUnpriced.text()).toContain('history.pnl.health.review_missing_prices');
    expect(unboundedUnpriced.props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        kind: IssueKind.MISSING_PRICE,
      },
    });
  });

  it('should omit toTimestamp when unset and pass only non-zero issue kinds to the data issues route', () => {
    const allTime = mountAlerts({
      health: makeHealth({
        openDataIssues: { byKind: { negative_balance: 1, rebasing_token: 0 }, total: 1 },
      }),
      numUnpricedEvents: 0,
    });
    expect(allTime.getComponent(RouterLinkStub).props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        kind: ['negative_balance'],
      },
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
      query: {
        kind: ['negative_balance'],
      },
    });

    const noKinds = mountAlerts({
      health: makeHealth({
        openDataIssues: { byKind: {}, total: 1 },
      }),
      numUnpricedEvents: 0,
    });
    expect(noKinds.getComponent(RouterLinkStub).props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
    });
  });

  it('should surface standalone processing running, failure, and not-started feedback when cost basis is not stale', () => {
    const running = mountAlerts({
      health: makeHealth({ stale: false }),
      numUnpricedEvents: 0,
      processingState: ProcessingState.RUNNING,
    });
    expect(running.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(running.find('[data-testid="pnl-processing-status-alert"]').exists()).toBe(false);
    const runningAlert = running.get('[data-testid="pnl-processing-running-alert"]');
    expect(runningAlert.attributes('data-type')).toBe('info');
    expect(runningAlert.text()).toContain('history.pnl.health.process_running');

    const notStarted = mountAlerts({
      health: makeHealth({ stale: false }),
      numUnpricedEvents: 0,
      processingState: ProcessingState.NOT_STARTED,
    });
    expect(notStarted.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(notStarted.find('[data-testid="pnl-processing-running-alert"]').exists()).toBe(false);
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

  it('should use empty-period stale copy when there are no realized events and staleness affects the period', () => {
    const unprocessedFromTs = Date.UTC(2026, 0, 15, 10, 0, 0);
    const endOf2025 = Math.floor(Date.UTC(2025, 11, 31, 23, 59, 59) / 1000);
    const endOf2026 = Math.floor(Date.UTC(2026, 11, 31, 23, 59, 59) / 1000);

    const emptyStaleWithDate = mountAlerts({
      hasRealizedEvents: false,
      health: makeHealth({ stale: true, unprocessedFromTs }),
      numUnpricedEvents: 0,
      toTimestamp: endOf2026,
    });
    const withDateAlert = emptyStaleWithDate.get('[data-testid="pnl-stale-alert"]');
    expect(withDateAlert.attributes('data-type')).toBe('warning');
    expect(withDateAlert.text()).toContain('history.pnl.health.stale_description_empty_from');
    expect(withDateAlert.text()).toContain('Jan 15, 2026 · UTC');
    expect(withDateAlert.text()).not.toContain('history.pnl.health.stale_description_from');

    const emptyStaleUnknownDate = mountAlerts({
      hasRealizedEvents: false,
      health: makeHealth({ stale: true, unprocessedFromTs: null }),
      numUnpricedEvents: 0,
      toTimestamp: endOf2026,
    });
    const unknownAlert = emptyStaleUnknownDate.get('[data-testid="pnl-stale-alert"]');
    expect(unknownAlert.attributes('data-type')).toBe('warning');
    expect(unknownAlert.text()).toContain('history.pnl.health.stale_description_empty');
    expect(unknownAlert.text()).not.toContain('history.pnl.health.stale_description_from');

    const emptyStaleAfterPeriod = mountAlerts({
      hasRealizedEvents: false,
      health: makeHealth({ stale: true, unprocessedFromTs }),
      numUnpricedEvents: 0,
      toTimestamp: endOf2025,
    });
    const afterAlert = emptyStaleAfterPeriod.get('[data-testid="pnl-stale-alert"]');
    expect(afterAlert.attributes('data-type')).toBe('info');
    expect(afterAlert.text()).toContain('history.pnl.health.stale_after_period_title');
    expect(afterAlert.text()).toContain('history.pnl.health.stale_after_period_description_empty');
    expect(afterAlert.text()).toContain('Jan 15, 2026 · UTC');
  });

  it('should surface unruled events inside incomplete inputs alert only on non-empty periods', () => {
    const nonEmpty = mountAlerts({
      hasRealizedEvents: true,
      health: makeHealth(),
      numUnpricedEvents: 0,
      unruledEventsCount: 4,
    });
    expect(nonEmpty.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(true);
    const unruledRow = nonEmpty.get('[data-testid="pnl-unruled-row"]');
    expect(unruledRow.text()).toContain('history.pnl.health.unruled_events::4');

    const rulesLink = nonEmpty.findAllComponents(RouterLinkStub)
      .find(link => link.attributes('data-testid') === 'pnl-unruled-rules-link');
    assert(rulesLink);
    expect(rulesLink.text()).toContain('history.pnl.health.review_accounting_rules');
    expect(rulesLink.props('to')).toEqual({ name: '/settings/accounting/' });

    const emptyOnlyUnruled = mountAlerts({
      hasRealizedEvents: false,
      health: makeHealth(),
      numUnpricedEvents: 0,
      unruledEventsCount: 4,
    });
    expect(emptyOnlyUnruled.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(false);
    expect(emptyOnlyUnruled.find('[data-testid="pnl-unruled-row"]').exists()).toBe(false);

    const emptyWithUnpriced = mountAlerts({
      hasRealizedEvents: false,
      health: makeHealth(),
      numUnpricedEvents: 1,
      unruledEventsCount: 4,
    });
    expect(emptyWithUnpriced.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(true);
    expect(emptyWithUnpriced.find('[data-testid="pnl-unpriced-row"]').exists()).toBe(true);
    expect(emptyWithUnpriced.find('[data-testid="pnl-unruled-row"]').exists()).toBe(false);
  });
});
