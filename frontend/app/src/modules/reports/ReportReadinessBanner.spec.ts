import type { RemediationRequest } from '@/modules/history/data-issues/use-data-issue-remediation-actions';
import type { ReportReadiness } from '@/modules/reports/readiness-types';
import type { IssueGroup } from '@/modules/reports/use-report-readiness';
import { mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h, nextTick, ref, shallowRef } from 'vue';
import { IssueKind } from '@/modules/history/data-issues/constants';
import ReportReadinessBanner from '@/modules/reports/ReportReadinessBanner.vue';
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

const state = await vi.hoisted(async () => {
  const { ref: refFn, shallowRef: shallowRefFn } = await import('vue');
  const remediation: { reload?: () => Promise<void> } = {};
  return {
    actionFailure: shallowRefFn<{ failure: unknown; title: string } | undefined>(),
    activeRequest: shallowRefFn<RemediationRequest | undefined>(),
    clearFailure: vi.fn(),
    clearUpdateCostBasisError: vi.fn(),
    enabled: true,
    error: shallowRefFn<unknown>(),
    groupedIssues: refFn<IssueGroup[]>([]),
    invertedRange: shallowRefFn<boolean>(false),
    isCostBasisRunning: shallowRefFn<boolean>(false),
    loading: shallowRefFn<boolean>(false),
    modelExpanded: shallowRefFn<boolean>(false),
    readiness: refFn<ReportReadiness | undefined>(),
    refresh: vi.fn().mockResolvedValue(undefined),
    refreshSummary: vi.fn().mockResolvedValue(undefined),
    remediation,
    runRemediation: vi.fn().mockResolvedValue(undefined),
    updateCostBasis: vi.fn().mockResolvedValue(undefined),
    updateCostBasisError: shallowRefFn<unknown>(),
  };
});

vi.mock('@/modules/reports/use-report-readiness', () => ({
  useReportReadiness: (): Record<string, unknown> => ({
    clearUpdateCostBasisError: state.clearUpdateCostBasisError,
    enabled: state.enabled,
    error: state.error,
    groupedIssues: state.groupedIssues,
    invertedRange: state.invertedRange,
    isCostBasisRunning: state.isCostBasisRunning,
    issuesError: shallowRef(undefined),
    issuesLoading: shallowRef(false),
    loading: state.loading,
    modelExpanded: state.modelExpanded,
    readiness: state.readiness,
    refresh: state.refresh,
    updateCostBasis: state.updateCostBasis,
    updateCostBasisError: state.updateCostBasisError,
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-summary', () => ({
  useDataIssuesSummary: (): Record<string, unknown> => ({
    refreshSummary: state.refreshSummary,
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issue-detail-actions', () => ({
  useIssueFailureSlot: (): Record<string, unknown> => ({
    clear: state.clearFailure,
    failedIssueId: shallowRef(undefined),
    failure: state.actionFailure,
    report: vi.fn(),
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issue-remediation-actions', () => ({
  useDataIssueRemediationActions: (reload: () => Promise<void>): Record<string, unknown> => {
    state.remediation.reload = reload;
    return {
      actionFailure: state.actionFailure,
      activeRequest: state.activeRequest,
      busy: shallowRef(false),
      hasModalOpen: shallowRef(false),
      modelEventForm: ref(undefined),
      modelMatchingOpen: shallowRef(false),
      modelPriceUpdate: ref(undefined),
      modelSubModalOpen: shallowRef(false),
      runRemediation: state.runRemediation,
      succeededRequest: shallowRef(undefined),
    };
  },
}));

function mountBanner(): VueWrapper<InstanceType<typeof ReportReadinessBanner>> {
  return mount(ReportReadinessBanner, {
    global: {
      plugins: [createPinia(), createRuiPlugin({})],
      stubs: {
        DataIssueRemediationModals: true,
        ReportReadinessChecklist: {
          emits: ['action', 'retry'],
          props: ['activeRequest', 'busy', 'error', 'groups', 'loading', 'succeededRequest', 'toTimestamp'],
          template: '<div data-testid="checklist-stub" />',
        },
        RouterLink: RouterLinkStub,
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
    set(state.activeRequest, undefined);
    set(state.error, undefined);
    set(state.groupedIssues, []);
    set(state.invertedRange, false);
    set(state.isCostBasisRunning, false);
    set(state.loading, false);
    set(state.modelExpanded, false);
    set(state.updateCostBasisError, undefined);
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
      numUnruledEvents: 0,
      openIssuesByKind: {},
      openIssuesCount: 0,
      ready: true,
      stale: false,
    });
  });

  it('should render the green Report ready badge and hide the checklist toggle when ready', () => {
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

  it('should hide the banner when readiness is cleared and idle', () => {
    set(state.readiness, undefined);
    set(state.loading, false);
    const wrapper = mountBanner();

    expect(wrapper.find('[data-testid="report-readiness-banner"]').exists()).toBe(false);
  });

  it('should say why there is nothing to check when the period starts after it ends', () => {
    set(state.readiness, undefined);
    set(state.loading, false);
    set(state.invertedRange, true);
    const wrapper = mountBanner();

    expect(wrapper.get('[data-testid="report-readiness-inverted-range"]').text()).toContain('profit_loss_report.readiness.inverted_range');
    expect(wrapper.find('[data-testid="report-readiness-badge"]').exists()).toBe(false);
  });

  it('should show a static icon, open-issue count, and update button when stale and idle, and spin only while running', async () => {
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
      numUnruledEvents: 0,
      openIssuesByKind: { [IssueKind.MISSING_PRICE]: 3 },
      openIssuesCount: 3,
      ready: false,
      stale: true,
    });
    const wrapper = mountBanner();

    expect(wrapper.get('[data-testid="report-readiness-banner"]').attributes('data-status')).toBe('stale');
    const badge = wrapper.get('[data-testid="report-readiness-badge"]');
    expect(badge.text()).toContain('profit_loss_report.readiness.stale_badge');
    expect(badge.find('.animate-spin').exists()).toBe(false);
    expect(wrapper.get('[data-testid="report-readiness-stale-open-issues"]').text()).toContain('profit_loss_report.readiness.blocked_badge');

    const updateButton = wrapper.get('[data-testid="report-readiness-update-cost-basis"]');
    await updateButton.trigger('click');
    expect(state.updateCostBasis).toHaveBeenCalledTimes(1);

    set(state.isCostBasisRunning, true);
    await nextTick();
    expect(wrapper.get('[data-testid="report-readiness-badge"]').text()).toContain('profit_loss_report.readiness.stale_running_badge');
    expect(wrapper.get('[data-testid="report-readiness-badge"]').find('.animate-spin').exists()).toBe(true);
  });

  it('should keep ready status while showing a non-blocking unruled-events pill linking to Accounting Rules', () => {
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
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

  it('should toggle the collapsible checklist when open issues exist and forward the period upper bound in seconds', async () => {
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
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
    expect(wrapper.findComponent(ReportReadinessChecklist).props('toTimestamp')).toBe(1710000000);
  });

  it('should fall back to the period end prop on View all when readiness has no evaluated bound', () => {
    set(state.readiness, {
      evaluatedThroughTs: null,
      numUnruledEvents: 0,
      openIssuesByKind: {},
      openIssuesCount: 0,
      ready: true,
      stale: false,
    });
    const wrapper = mountBanner();

    expect(JSON.parse(wrapper.get('[data-testid="report-readiness-inbox-link"]').attributes('href') ?? '')).toStrictEqual({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: { toTimestamp: '1710000000' },
    });
  });

  it('should render Confirmed issues and View all as single anchor links without nested buttons', () => {
    const wrapper = mountBanner();

    const confirmedLink = wrapper.get('[data-testid="report-readiness-confirmed-link"]');
    expect(confirmedLink.element.tagName).toBe('A');
    expect(confirmedLink.find('button').exists()).toBe(false);
    expect(confirmedLink.attributes('href')).toBe(JSON.stringify({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: { manualOnly: 'true', toTimestamp: '1710000000' },
    }));

    const inboxLink = wrapper.get('[data-testid="report-readiness-inbox-link"]');
    expect(inboxLink.element.tagName).toBe('A');
    expect(inboxLink.find('button').exists()).toBe(false);
    expect(inboxLink.attributes('href')).toBe(JSON.stringify({
      name: '/history/data-issues/[[tab]]',
      params: { tab: 'issues' },
      query: { toTimestamp: '1710000000' },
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

  it('should render actionFailure or updateCostBasisError with title and message', async () => {
    set(state.actionFailure, { failure: new Error('Issue already resolved'), title: 'Action failed' });
    const wrapper = mountBanner();

    const strip = wrapper.get('[data-testid="report-readiness-action-failure"]');
    expect(strip.text()).toContain('Action failed');
    expect(strip.text()).toContain('Issue already resolved');

    set(state.actionFailure, undefined);
    set(state.updateCostBasisError, new Error('Task rejected'));
    await nextTick();
    expect(wrapper.get('[data-testid="report-readiness-action-failure"]').text()).toContain('profit_loss_report.readiness.update_cost_basis_error');
    expect(wrapper.get('[data-testid="report-readiness-action-failure"]').text()).toContain('Task rejected');
  });

  it('should clear failures on manual refresh and checklist retry', async () => {
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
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
    expect(state.clearUpdateCostBasisError).toHaveBeenCalledTimes(1);
    expect(state.refresh).toHaveBeenCalledTimes(1);

    wrapper.findComponent(ReportReadinessChecklist).vm.$emit('retry');
    await nextTick();
    expect(state.clearFailure).toHaveBeenCalledTimes(2);
    expect(state.clearUpdateCostBasisError).toHaveBeenCalledTimes(2);
    expect(state.refresh).toHaveBeenCalledTimes(2);
  });

  it('should clear actionFailure when the period range changes or open issues resolve to zero', async () => {
    set(state.readiness, {
      evaluatedThroughTs: 1710000000000,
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
