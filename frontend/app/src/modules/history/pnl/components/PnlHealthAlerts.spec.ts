import type { PnlHealth, PnlSummaryFilter, PnlUnruledEvent } from '@/modules/history/pnl/types';
import { makePnlSummary, makePnlTotals, makePnlUnruledEvent } from '@test/fixtures/pnl-report';
import { RuiAlertStub } from '@test/stubs/RuiAlert';
import { mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, nextTick } from 'vue';
import { IssueKind } from '@/modules/history/data-issues/constants';
import PnlHealthAlerts from '@/modules/history/pnl/components/PnlHealthAlerts.vue';
import { formatUtcDate } from '@/modules/history/pnl/pnl-period';
import { ProcessingState } from '@/modules/statistics/historical-balances/use-historical-balances-processing';

const { mockLocale } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return { mockLocale: ref<string>('') };
});

vi.mock('vue-i18n', async () => {
  const { mockT } = await import('@test/i18n');
  return {
    useI18n: (): { locale: typeof mockLocale; t: typeof mockT; te: typeof mockT } => ({ locale: mockLocale, t: mockT, te: mockT }),
  };
});

const RuiButtonStub = defineComponent({
  inheritAttrs: false,
  props: {
    disabled: { default: false, type: Boolean },
    loading: { default: false, type: Boolean },
  },
  template: '<button v-bind="$attrs" :disabled="disabled" :data-loading="String(loading)"><slot /></button>',
});

const JAN_15_2026_MS = Date.UTC(2026, 0, 15, 10, 0, 0);
const END_OF_2025 = Math.floor(Date.UTC(2025, 11, 31, 23, 59, 59) / 1000);
const END_OF_2026 = Math.floor(Date.UTC(2026, 11, 31, 23, 59, 59) / 1000);

function makeHealth(overrides: Partial<PnlHealth> = {}): PnlHealth {
  return {
    openDataIssues: { byKind: {}, total: 0 },
    stale: false,
    unprocessedFromTs: null,
    ...overrides,
  };
}

function mountAlerts(props: {
  filter?: PnlSummaryFilter;
  fromTimestamp?: number;
  hasRealizedEvents?: boolean;
  health?: PnlHealth;
  numUnpricedEvents?: number;
  processingFailure?: string;
  processingState?: ProcessingState;
  toTimestamp?: number;
  unruledEvents?: PnlUnruledEvent[];
  unruledEventsCount?: number;
  updating?: boolean;
} = {}): VueWrapper {
  const {
    filter,
    fromTimestamp,
    hasRealizedEvents = true,
    health = makeHealth(),
    numUnpricedEvents = 0,
    toTimestamp,
    unruledEvents = [],
    unruledEventsCount = unruledEvents.length,
    ...rest
  } = props;
  return mount(PnlHealthAlerts, {
    global: {
      stubs: {
        PnlUnruledEvents: defineComponent({
          emits: ['dialog-open', 'saved'],
          name: 'PnlUnruledEvents',
          props: { disabled: Boolean, events: { required: true, type: Array } },
          template: '<button data-testid="unruled-save" :disabled="disabled" @click="$emit(\'saved\')">{{ events.length }}</button>',
        }),
        RouterLink: RouterLinkStub,
        RuiAlert: RuiAlertStub,
        RuiButton: RuiButtonStub,
      },
    },
    props: {
      filter: filter ?? { fromTimestamp, toTimestamp },
      summary: makePnlSummary({
        health,
        totals: makePnlTotals({ numEvents: hasRealizedEvents ? 10 : 0, numUnpricedEvents }),
        unruledEvents,
        unruledEventsCount,
      }),
      processingState: ProcessingState.IDLE,
      ...rest,
    },
  });
}

function getLink(wrapper: VueWrapper, testId: string): VueWrapper<InstanceType<typeof RouterLinkStub>> {
  const link = wrapper.findAllComponents(RouterLinkStub)
    .find(item => item.attributes('data-testid') === testId);
  assert(link);
  return link;
}

describe('pnl health alerts', () => {
  beforeEach(() => {
    set(mockLocale, '');
  });

  it('should render nothing when cost basis is fresh and inputs are complete', () => {
    const wrapper = mountAlerts();

    expect(wrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-processing-running-alert"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="pnl-processing-status-alert"]').exists()).toBe(false);
  });

  it.each([
    {
      expectedAlertType: 'warning',
      expectedDescription: 'history.pnl.health.stale_description_from',
      expectedTitle: 'history.pnl.health.stale_title',
      hasRealizedEvents: true,
      label: 'in-period (non-empty)',
      toTimestamp: END_OF_2026,
    },
    {
      expectedAlertType: 'info',
      expectedDescription: 'history.pnl.health.stale_after_period_description',
      expectedTitle: 'history.pnl.health.stale_after_period_title',
      hasRealizedEvents: true,
      label: 'after-period (non-empty)',
      toTimestamp: END_OF_2025,
    },
    {
      expectedAlertType: 'warning',
      expectedDescription: 'history.pnl.health.stale_description_empty_from',
      expectedTitle: 'history.pnl.health.stale_title',
      hasRealizedEvents: false,
      label: 'in-period (empty)',
      toTimestamp: END_OF_2026,
    },
    {
      expectedAlertType: 'info',
      expectedDescription: 'history.pnl.health.stale_after_period_description_empty',
      expectedTitle: 'history.pnl.health.stale_after_period_title',
      hasRealizedEvents: false,
      label: 'after-period (empty)',
      toTimestamp: END_OF_2025,
    },
  ])('should format unprocessedFromTs and select stale copy and severity for $label', async ({
    expectedAlertType,
    expectedDescription,
    expectedTitle,
    hasRealizedEvents,
    toTimestamp,
  }) => {
    const wrapper = mountAlerts({
      hasRealizedEvents,
      health: makeHealth({ stale: true, unprocessedFromTs: JAN_15_2026_MS }),
      toTimestamp,
    });

    const alert = wrapper.get('[data-testid="pnl-stale-alert"]');
    expect(alert.attributes('data-type')).toBe(expectedAlertType);
    expect(alert.text()).toContain(expectedTitle);
    expect(alert.text()).toContain(expectedDescription);
    expect(alert.text()).toContain('Jan 15, 2026 · UTC');

    await wrapper.get('[data-testid="pnl-process-now"]').trigger('click');
    expect(wrapper.emitted('process-now')).toHaveLength(1);
  });

  it('should format unprocessedFromTs using the active i18n locale in UTC', () => {
    const mar15Ms = Date.UTC(2026, 2, 15, 10, 0, 0);
    set(mockLocale, 'de');

    const wrapper = mountAlerts({
      health: makeHealth({ stale: true, unprocessedFromTs: mar15Ms }),
      toTimestamp: END_OF_2026,
    });

    const alertText = wrapper.get('[data-testid="pnl-stale-alert"]').text();
    expect(alertText).toContain(`${formatUtcDate(new Date(mar15Ms), 'de')} · UTC`);
    expect(alertText).not.toContain('Mar 15, 2026');
  });

  it.each([
    {
      expectedDescription: 'history.pnl.health.stale_description',
      hasRealizedEvents: true,
      label: 'null unprocessedFromTs (non-empty)',
      unprocessedFromTs: null,
    },
    {
      expectedDescription: 'history.pnl.health.stale_description',
      hasRealizedEvents: true,
      label: 'zero unprocessedFromTs sentinel',
      unprocessedFromTs: 0,
    },
    {
      expectedDescription: 'history.pnl.health.stale_description_empty',
      hasRealizedEvents: false,
      label: 'null unprocessedFromTs (empty)',
      unprocessedFromTs: null,
    },
  ])('should fall back to undated stale warning for $label', ({
    expectedDescription,
    hasRealizedEvents,
    unprocessedFromTs,
  }) => {
    const wrapper = mountAlerts({
      hasRealizedEvents,
      health: makeHealth({ stale: true, unprocessedFromTs }),
      toTimestamp: END_OF_2025,
    });

    const alert = wrapper.get('[data-testid="pnl-stale-alert"]');
    expect(alert.attributes('data-type')).toBe('warning');
    expect(alert.text()).toContain('history.pnl.health.stale_title');
    expect(alert.text()).toContain(expectedDescription);
    expect(alert.text()).not.toContain('history.pnl.health.stale_description_from');
    expect(alert.text()).not.toContain('Jan 1, 1970');
  });

  it('should replace the stale banner with the in-progress banner while cost basis processing is running', () => {
    const staleRunningWrapper = mountAlerts({
      hasRealizedEvents: false,
      health: makeHealth({ stale: true, unprocessedFromTs: JAN_15_2026_MS }),
      processingState: ProcessingState.RUNNING,
      toTimestamp: END_OF_2026,
    });

    expect(staleRunningWrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    expect(staleRunningWrapper.find('[data-testid="pnl-process-now"]').exists()).toBe(false);
    const alert = staleRunningWrapper.get('[data-testid="pnl-processing-running-alert"]');
    expect(alert.attributes('data-type')).toBe('info');
    expect(alert.text()).toContain('history.pnl.health.process_running_title');
    expect(alert.get('[data-testid="pnl-process-running"]').text()).toContain('history.pnl.health.process_running');
    expect(alert.text()).not.toContain('history.pnl.health.stale_description_empty_from');
    expect(alert.text()).not.toContain('Jan 15, 2026');
  });

  it.each([
    {
      expectedAlertTestId: 'pnl-processing-status-alert',
      expectedAlertType: 'warning',
      expectedStatusTestId: 'pnl-process-not-started',
      expectedText: 'history.pnl.health.process_not_started',
      processingState: ProcessingState.NOT_STARTED,
    },
    {
      expectedAlertTestId: 'pnl-processing-status-alert',
      expectedAlertType: 'error',
      expectedStatusTestId: 'pnl-process-failed',
      expectedText: 'history.pnl.health.process_failed::Database locked',
      processingFailure: 'Database locked',
      processingState: ProcessingState.FAILED,
    },
  ])('should show $processingState feedback inside stale alert when stale and as standalone alert when fresh', ({
    expectedAlertTestId,
    expectedAlertType,
    expectedStatusTestId,
    expectedText,
    processingFailure,
    processingState,
  }) => {
    const staleWrapper = mountAlerts({
      health: makeHealth({ stale: true }),
      processingFailure,
      processingState,
    });
    expect(staleWrapper.get(`[data-testid="${expectedStatusTestId}"]`).text()).toContain(expectedText);
    expect(staleWrapper.find(`[data-testid="${expectedAlertTestId}"]`).exists()).toBe(false);
    expect(staleWrapper.get('[data-testid="pnl-process-now"]').attributes('data-loading')).toBe('false');

    const freshWrapper = mountAlerts({
      health: makeHealth({ stale: false }),
      processingFailure,
      processingState,
    });
    expect(freshWrapper.find('[data-testid="pnl-stale-alert"]').exists()).toBe(false);
    const standalone = freshWrapper.get(`[data-testid="${expectedAlertTestId}"]`);
    expect(standalone.attributes('data-type')).toBe(expectedAlertType);
    expect(standalone.get(`[data-testid="${expectedStatusTestId}"]`).text()).toContain(expectedText);
  });

  it('should route unpriced events to report-scoped missing_price issues when open, otherwise fall back to cost basis events', () => {
    const fallback = mountAlerts({
      fromTimestamp: 1735689600,
      health: makeHealth({
        openDataIssues: { byKind: { negative_balance: 1 }, total: 1 },
      }),
      numUnpricedEvents: 4,
      toTimestamp: 1767225599,
    });
    const fallbackLink = getLink(fallback, 'pnl-unpriced-link');
    expect(fallbackLink.text()).toContain('history.pnl.health.inspect_unpriced');
    expect(fallbackLink.props('to')).toEqual({
      name: '/history/events/',
      query: {
        fromTimestamp: '1735689600',
        inclusiveEndSecond: 'true',
        overlay: 'cost_basis',
        toTimestamp: '1767225599',
      },
    });

    const missingPriceBounded = mountAlerts({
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
    const boundedLink = getLink(missingPriceBounded, 'pnl-unpriced-link');
    expect(boundedLink.text()).toContain('history.pnl.health.review_missing_prices');
    expect(boundedLink.props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        kind: IssueKind.MISSING_PRICE,
        pnlFromTimestamp: '1735689600',
        pnlReportScope: 'true',
        pnlToTimestamp: '1767225599',
      },
    });

    const missingPriceStartOnly = mountAlerts({
      fromTimestamp: 1735689600,
      health: makeHealth({
        openDataIssues: { byKind: { [IssueKind.MISSING_PRICE]: 1 }, total: 1 },
      }),
      numUnpricedEvents: 1,
    });
    expect(getLink(missingPriceStartOnly, 'pnl-unpriced-link').props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        kind: IssueKind.MISSING_PRICE,
        pnlFromTimestamp: '1735689600',
        pnlReportScope: 'true',
      },
    });

    const missingPriceEndOnly = mountAlerts({
      health: makeHealth({
        openDataIssues: { byKind: { [IssueKind.MISSING_PRICE]: 1 }, total: 1 },
      }),
      numUnpricedEvents: 1,
      toTimestamp: 1767225599,
    });
    expect(getLink(missingPriceEndOnly, 'pnl-unpriced-link').props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        kind: IssueKind.MISSING_PRICE,
        pnlReportScope: 'true',
        pnlToTimestamp: '1767225599',
      },
    });
  });

  it('should format open data issue kinds and route with report scope bounds in unix seconds', () => {
    const bounded = mountAlerts({
      fromTimestamp: 1735689600,
      health: makeHealth({
        openDataIssues: {
          byKind: { custom_issue_type: 1, negative_balance: 1, rebasing_token: 0, unmatched_bridge: 2 },
          total: 4,
        },
      }),
      toTimestamp: 1767225599,
    });

    const issuesText = bounded.get('[data-testid="pnl-data-issues-row"]').text();
    expect(issuesText).toContain('1 Custom issue type');
    expect(issuesText).toContain('1 data_issues.kind.negative_balance');
    expect(issuesText).toContain('2 data_issues.kind.unmatched_bridge');
    expect(issuesText).not.toContain('rebasing_token');
    expect(getLink(bounded, 'pnl-data-issues-link').props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        pnlFromTimestamp: '1735689600',
        pnlReportScope: 'true',
        pnlToTimestamp: '1767225599',
      },
    });

    const startOnly = mountAlerts({
      fromTimestamp: 1735689600,
      health: makeHealth({ openDataIssues: { byKind: { negative_balance: 1, rebasing_token: 0 }, total: 1 } }),
    });
    expect(getLink(startOnly, 'pnl-data-issues-link').props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        pnlFromTimestamp: '1735689600',
        pnlReportScope: 'true',
      },
    });

    const endOnly = mountAlerts({
      health: makeHealth({ openDataIssues: { byKind: { negative_balance: 1 }, total: 1 } }),
      toTimestamp: 1767225599,
    });
    expect(getLink(endOnly, 'pnl-data-issues-link').props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        pnlReportScope: 'true',
        pnlToTimestamp: '1767225599',
      },
    });

    const allTime = mountAlerts({
      health: makeHealth({ openDataIssues: { byKind: {}, total: 1 } }),
    });
    expect(getLink(allTime, 'pnl-data-issues-link').props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: {
        pnlReportScope: 'true',
      },
    });
  });

  it('should link upstream price issues even when no events were directly excluded', async () => {
    const wrapper = mountAlerts({
      health: makeHealth({ openDataIssues: { byKind: { missing_price: 14 }, total: 14 } }),
    });
    const row = wrapper.get('[data-testid="pnl-unpriced-row"]');
    expect(row.text()).toContain('history.pnl.health.price_dependencies::14');
    expect(row.text()).not.toContain('history.pnl.health.unpriced_events');
    await getLink(wrapper, 'pnl-unpriced-link').trigger('click');
    expect(wrapper.emitted('review-issues')).toHaveLength(1);
    expect(wrapper.find('[data-testid="pnl-data-issues-link"]').exists()).toBe(false);
  });

  it('should let a user review events even when none realized PnL and forward a saved rule', async () => {
    const wrapper = mountAlerts({ hasRealizedEvents: false, unruledEvents: [makePnlUnruledEvent({ eventIdentifier: 91 })] });
    const save = wrapper.get('[data-testid="unruled-save"]');
    expect(save.text()).toBe('1');
    await save.trigger('click');
    expect(wrapper.emitted('rule-saved')).toHaveLength(1);
    await wrapper.setProps({ processingState: ProcessingState.RUNNING });
    expect(save.attributes('disabled')).toBeDefined();
  });

  it('should keep the unruled editor mounted while its dialog is open even if the last unmatched event disappears', async () => {
    const wrapper = mountAlerts({ hasRealizedEvents: false, unruledEvents: [makePnlUnruledEvent({ eventIdentifier: 91 })] });
    wrapper.getComponent({ name: 'PnlUnruledEvents' }).vm.$emit('dialog-open', true);
    await wrapper.setProps({ summary: makePnlSummary({ totals: makePnlTotals({ numEvents: 0 }), unruledEvents: [], unruledEventsCount: 0 }) });
    expect(wrapper.find('[data-testid="unruled-save"]').exists()).toBe(true);

    wrapper.getComponent({ name: 'PnlUnruledEvents' }).vm.$emit('dialog-open', false);
    await nextTick();
    expect(wrapper.find('[data-testid="unruled-save"]').exists()).toBe(false);
  });

  it('should report the actual processing failure and handle an absent reason', async () => {
    const wrapper = mountAlerts({ processingFailure: 'Unavailable prices', processingState: ProcessingState.RUN_FAILED });
    expect(wrapper.text()).toContain('history.pnl.health.run_failed_reason::Unavailable prices');
    await wrapper.setProps({ processingFailure: undefined });
    expect(wrapper.text()).toContain('history.pnl.health.run_failed');
    expect(wrapper.text()).not.toContain('history.pnl.health.run_failed_reason');
  });

  it('should fall back to the settings link for non-empty legacy reports without event details', () => {
    const nonEmpty = mountAlerts({ hasRealizedEvents: true, unruledEventsCount: 4 });
    expect(nonEmpty.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(true);
    expect(nonEmpty.get('[data-testid="pnl-unruled-row"]').text()).toContain('history.pnl.health.unruled_events::4');
    const rulesLink = getLink(nonEmpty, 'pnl-unruled-rules-link');
    expect(rulesLink.text()).toContain('history.pnl.health.review_accounting_rules');
    expect(rulesLink.props('to')).toEqual({ name: '/settings/accounting/' });

    const emptyOnlyUnruled = mountAlerts({ hasRealizedEvents: false, unruledEventsCount: 4 });
    expect(emptyOnlyUnruled.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(false);

    const emptyWithUnpriced = mountAlerts({
      hasRealizedEvents: false,
      numUnpricedEvents: 1,
      unruledEventsCount: 4,
    });
    expect(emptyWithUnpriced.find('[data-testid="pnl-incomplete-alert"]').exists()).toBe(true);
    expect(emptyWithUnpriced.find('[data-testid="pnl-unpriced-row"]').exists()).toBe(true);
    expect(emptyWithUnpriced.find('[data-testid="pnl-unruled-row"]').exists()).toBe(false);
  });

  it('should mark snapshot alerts as updating and disable pointer and keyboard activation while keeping global processing banner active', async () => {
    const wrapper = mountAlerts({
      fromTimestamp: 1672531200,
      hasRealizedEvents: true,
      health: makeHealth({
        openDataIssues: { byKind: { [IssueKind.MISSING_PRICE]: 2, [IssueKind.NEGATIVE_BALANCE]: 1 }, total: 3 },
        stale: true,
        unprocessedFromTs: JAN_15_2026_MS,
      }),
      numUnpricedEvents: 2,
      toTimestamp: 1704067199,
      unruledEventsCount: 1,
      updating: true,
    });

    const staleAlert = wrapper.get('[data-testid="pnl-stale-alert"]');
    expect(staleAlert.attributes('aria-busy')).toBe('true');
    expect(staleAlert.attributes('inert')).toBeDefined();
    expect(staleAlert.classes()).toContain('opacity-60');
    expect(staleAlert.classes()).toContain('pointer-events-none');

    const processButton = wrapper.get('[data-testid="pnl-process-now"]');
    expect(processButton.attributes('disabled')).toBeDefined();
    await processButton.trigger('click');
    expect(wrapper.emitted('process-now')).toBeUndefined();

    const incompleteAlert = wrapper.get('[data-testid="pnl-incomplete-alert"]');
    expect(incompleteAlert.attributes('aria-busy')).toBe('true');
    expect(incompleteAlert.attributes('inert')).toBeDefined();
    expect(incompleteAlert.classes()).toContain('opacity-60');
    expect(incompleteAlert.classes()).toContain('pointer-events-none');
    expect(wrapper.findAllComponents(RouterLinkStub)).toHaveLength(0);

    for (const testId of ['pnl-unpriced-link', 'pnl-data-issues-link', 'pnl-unruled-rules-link']) {
      const disabledLink = wrapper.get(`[data-testid="${testId}"]`);
      expect(disabledLink.attributes('role')).toBe('link');
      expect(disabledLink.attributes('aria-disabled')).toBe('true');
      expect(disabledLink.attributes('href')).toBeUndefined();
      expect(disabledLink.attributes('tabindex')).toBeUndefined();
    }

    await wrapper.setProps({ filter: { fromTimestamp: 1735689600, toTimestamp: 1767225599 }, updating: false });
    expect(wrapper.get('[data-testid="pnl-incomplete-alert"]').attributes('aria-busy')).toBe('false');
    expect(wrapper.get('[data-testid="pnl-incomplete-alert"]').attributes('inert')).toBeUndefined();
    const updatedScope = {
      pnlFromTimestamp: '1735689600',
      pnlReportScope: 'true',
      pnlToTimestamp: '1767225599',
    };
    expect(getLink(wrapper, 'pnl-data-issues-link').props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: updatedScope,
    });
    expect(getLink(wrapper, 'pnl-unpriced-link').props('to')).toEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: { ...updatedScope, kind: IssueKind.MISSING_PRICE },
    });

    const runningWhileUpdating = mountAlerts({
      health: makeHealth({ stale: true }),
      processingState: ProcessingState.RUNNING,
      updating: true,
    });
    const runningAlert = runningWhileUpdating.get('[data-testid="pnl-processing-running-alert"]');
    expect(runningAlert.attributes('inert')).toBeUndefined();
    expect(runningAlert.classes()).not.toContain('opacity-60');
  });
});
