import type { ReportReadiness } from '@/modules/reports/readiness-types';
import type { IssueGroup } from '@/modules/reports/use-report-readiness';
import { mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, ref, shallowRef } from 'vue';
import { IssueKind } from '@/modules/history/data-issues/constants';
import ReportReadinessBanner from '@/modules/reports/ReportReadinessBanner.vue';
import ReportReadinessChecklist from '@/modules/reports/ReportReadinessChecklist.vue';
import { createRuiPlugin } from '@/plugins/rui';

const state = await vi.hoisted(async () => {
  const { ref: refFn, shallowRef: shallowRefFn } = await import('vue');
  const remediation: { reload?: () => Promise<void> } = {};
  return {
    actionFailure: shallowRefFn<{ failure: unknown; title: string } | undefined>(),
    clearFailure: vi.fn(),
    enabled: true,
    error: shallowRefFn<unknown>(),
    groupedIssues: refFn<IssueGroup[]>([]),
    loading: shallowRefFn<boolean>(false),
    modelExpanded: shallowRefFn<boolean>(false),
    readiness: refFn<ReportReadiness | undefined>(),
    refresh: vi.fn().mockResolvedValue(undefined),
    refreshSummary: vi.fn().mockResolvedValue(undefined),
    remediation,
    runRemediation: vi.fn().mockResolvedValue(undefined),
  };
});

vi.mock('@/modules/reports/use-report-readiness', () => ({
  useReportReadiness: (): Record<string, unknown> => ({
    enabled: state.enabled,
    error: state.error,
    groupedIssues: state.groupedIssues,
    issuesError: shallowRef(undefined),
    issuesLoading: shallowRef(false),
    loading: state.loading,
    modelExpanded: state.modelExpanded,
    readiness: state.readiness,
    refresh: state.refresh,
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-summary', () => ({
  useDataIssuesSummary: (): Record<string, unknown> => ({
    refreshSummary: state.refreshSummary,
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issue-remediation-actions', () => ({
  useDataIssueRemediationActions: (reload: () => Promise<void>): Record<string, unknown> => {
    state.remediation.reload = reload;
    return {
      actionFailure: state.actionFailure,
      busy: shallowRef(false),
      clearFailure: state.clearFailure,
      hasModalOpen: shallowRef(false),
      modelEventForm: ref(undefined),
      modelMatchingOpen: shallowRef(false),
      modelPriceUpdate: ref(undefined),
      modelSubModalOpen: shallowRef(false),
      onModalSaved: vi.fn(),
      runRemediation: state.runRemediation,
    };
  },
}));

function mountBanner(): VueWrapper<InstanceType<typeof ReportReadinessBanner>> {
  return mount(ReportReadinessBanner, {
    global: {
      plugins: [createPinia(), createRuiPlugin({})],
      stubs: {
        DataIssueRemediationModals: true,
        ReportReadinessChecklist: { emits: ['action', 'retry'], template: '<div data-testid="checklist-stub" />' },
        RouterLink: { props: ['to'], template: '<a :data-to="JSON.stringify(to)"><slot /></a>' },
      },
    },
    props: { endTs: 1710000000, startTs: 1700000000 },
  });
}

describe('reportReadinessBanner', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    state.enabled = true;
    state.remediation.reload = undefined;
    set(state.actionFailure, undefined);
    set(state.error, undefined);
    set(state.groupedIssues, []);
    set(state.loading, false);
    set(state.modelExpanded, false);
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
      numUnpricedEvents: 0,
      numUnruledEvents: 0,
      openIssuesByKind: {},
      openIssuesCount: 0,
      ready: true,
      stale: false,
    });
  });

  it('should render the green Report Ready badge and hide the checklist toggle when ready', () => {
    const wrapper = mountBanner();

    expect(wrapper.get('[data-testid="report-readiness-banner"]').attributes('data-status')).toBe('ready');
    expect(wrapper.get('[data-testid="report-readiness-badge"]').text()).toContain('profit_loss_report.readiness.ready_badge');
    expect(wrapper.find('[data-testid="report-readiness-toggle"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="report-readiness-unruled-pill"]').exists()).toBe(false);
  });

  it('should render a neutral loading status while initial readiness is being fetched', () => {
    set(state.readiness, undefined);
    set(state.loading, true);
    const wrapper = mountBanner();

    expect(wrapper.get('[data-testid="report-readiness-banner"]').attributes('data-status')).toBe('loading');
    expect(wrapper.get('[data-testid="report-readiness-badge"]').text()).toContain('profit_loss_report.readiness.loading_badge');
    expect(wrapper.text()).toContain('profit_loss_report.readiness.loading_hint');
  });

  it('should show stale status when cost basis is stale even if openIssuesCount is 0', () => {
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
      numUnpricedEvents: 0,
      numUnruledEvents: 0,
      openIssuesByKind: {},
      openIssuesCount: 0,
      ready: false,
      stale: true,
    });
    const wrapper = mountBanner();

    expect(wrapper.get('[data-testid="report-readiness-banner"]').attributes('data-status')).toBe('stale');
    expect(wrapper.get('[data-testid="report-readiness-badge"]').text()).toContain('profit_loss_report.readiness.stale_badge');
  });

  it('should keep ready status while showing a non-blocking unruled-events pill linking to Accounting Rules', () => {
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
      numUnpricedEvents: 0,
      numUnruledEvents: 5,
      openIssuesByKind: {},
      openIssuesCount: 0,
      ready: true,
      stale: false,
    });
    const wrapper = mountBanner();

    expect(wrapper.get('[data-testid="report-readiness-banner"]').attributes('data-status')).toBe('ready');
    const pill = wrapper.get('[data-testid="report-readiness-unruled-pill"]');
    expect(pill.attributes('data-to')).toBe(JSON.stringify({ name: '/settings/accounting/' }));
  });

  it('should toggle the collapsible checklist when open issues exist', async () => {
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
      numUnpricedEvents: 2,
      numUnruledEvents: 0,
      openIssuesByKind: { [IssueKind.MISSING_PRICE]: 2 },
      openIssuesCount: 2,
      ready: false,
      stale: false,
    });
    const wrapper = mountBanner();

    expect(wrapper.get('[data-testid="report-readiness-banner"]').attributes('data-status')).toBe('blocked');
    expect(wrapper.find('[data-testid="checklist-stub"]').exists()).toBe(false);

    await wrapper.get('[data-testid="report-readiness-toggle"]').trigger('click');

    expect(get(state.modelExpanded)).toBe(true);
    expect(wrapper.find('[data-testid="checklist-stub"]').exists()).toBe(true);
  });

  it('should link to the Confirmed issues audit view', () => {
    const wrapper = mountBanner();

    const link = wrapper.find('[data-testid="report-readiness-confirmed-link"]').element.closest('a');
    expect(link?.getAttribute('data-to')).toBe(JSON.stringify({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: { manualOnly: 'true' },
    }));
  });

  it('should refresh both report readiness and the shared data-issues summary after remediation', async () => {
    mountBanner();

    await state.remediation.reload?.();

    expect(state.refresh).toHaveBeenCalledTimes(1);
    expect(state.refreshSummary).toHaveBeenCalledTimes(1);
  });

  it('should not render the banner when readiness is disabled', () => {
    state.enabled = false;
    const wrapper = mountBanner();

    expect(wrapper.find('[data-testid="report-readiness-banner"]').exists()).toBe(false);
  });

  it('should render the load error FailureStrip and clear action failure on retry', async () => {
    set(state.error, new Error('Backend unavailable'));
    const wrapper = mountBanner();

    const errorStrip = wrapper.get('[data-testid="report-readiness-error"]');
    expect(errorStrip.text()).toContain('profit_loss_report.readiness.load_error');
    expect(errorStrip.text()).toContain('Backend unavailable');
    expect(wrapper.find('[data-testid="report-readiness-badge"]').exists()).toBe(false);

    await errorStrip.get('[data-testid="failure-strip-retry"]').trigger('click');

    expect(state.clearFailure).toHaveBeenCalledTimes(1);
    expect(state.refresh).toHaveBeenCalledTimes(1);
  });

  it('should render actionFailure with its title and error message', () => {
    set(state.actionFailure, { failure: new Error('Issue already resolved'), title: 'Action failed' });
    const wrapper = mountBanner();

    const strip = wrapper.get('[data-testid="report-readiness-action-failure"]');
    expect(strip.text()).toContain('Action failed');
    expect(strip.text()).toContain('Issue already resolved');
  });

  it('should clear actionFailure on manual refresh and checklist retry', async () => {
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
      numUnpricedEvents: 1,
      numUnruledEvents: 0,
      openIssuesByKind: { [IssueKind.MISSING_PRICE]: 1 },
      openIssuesCount: 1,
      ready: false,
      stale: false,
    });
    set(state.modelExpanded, true);
    set(state.actionFailure, { failure: new Error('Conflict'), title: 'Action failed' });
    const wrapper = mountBanner();

    await wrapper.get('[data-testid="report-readiness-refresh"]').trigger('click');
    expect(state.clearFailure).toHaveBeenCalledTimes(1);
    expect(state.refresh).toHaveBeenCalledTimes(1);

    wrapper.findComponent(ReportReadinessChecklist).vm.$emit('retry');
    await nextTick();
    expect(state.clearFailure).toHaveBeenCalledTimes(2);
    expect(state.refresh).toHaveBeenCalledTimes(2);
  });

  it('should clear actionFailure when the period range changes or open issues resolve to zero', async () => {
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
      numUnpricedEvents: 1,
      numUnruledEvents: 0,
      openIssuesByKind: { [IssueKind.MISSING_PRICE]: 1 },
      openIssuesCount: 1,
      ready: false,
      stale: false,
    });
    set(state.actionFailure, { failure: new Error('Conflict'), title: 'Action failed' });
    const wrapper = mountBanner();

    await wrapper.setProps({ endTs: 1720000000 });
    expect(state.clearFailure).toHaveBeenCalledTimes(1);

    state.clearFailure.mockClear();
    set(state.readiness, {
      evaluatedThroughTs: 1720000000000,
      numUnpricedEvents: 0,
      numUnruledEvents: 0,
      openIssuesByKind: {},
      openIssuesCount: 0,
      ready: true,
      stale: false,
    });
    await nextTick();
    expect(state.clearFailure).toHaveBeenCalledTimes(1);
  });
});
