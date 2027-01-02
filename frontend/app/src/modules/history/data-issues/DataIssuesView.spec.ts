import type { LocationQuery } from 'vue-router';
import type { SpamPrediction, SpamPredictionResponse, SpamPredictionToken } from '@/modules/assets/api/use-asset-spam-prediction-api';
import type { ParamSource } from '@/modules/core/table/param-sources';
import type { DataIssue, MissingCostBasisSummary } from '@/modules/history/data-issues/schemas';
import type { DataIssueError } from '@/modules/history/data-issues/types';
import type { UseDataIssueRemediationActionsOptions } from '@/modules/history/data-issues/use-data-issue-remediation-actions';
import type { DetectionResult } from '@/modules/history/data-issues/use-data-issues-detection';
import type { DataIssuesProcessingSnapshot } from '@/modules/history/data-issues/use-data-issues-health';
import type { NamedFailure } from '@/modules/shell/components/named-failure';
import { makePnlSummary } from '@test/fixtures/pnl-report';
import { RuiAlertStub } from '@test/stubs/RuiAlert';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { err } from 'plainfp/result';
import { afterEach, beforeEach, describe, expect, it, type Mock, vi } from 'vitest';
import { nextTick, type Ref, ref, shallowRef } from 'vue';
import { RequestFailed, type RequestFailure } from '@/modules/core/api/request-result';
import { beginSession, endSession } from '@/modules/core/session/session-lifecycle';
import DataIssueDetailDrawer from '@/modules/history/data-issues/components/DataIssueDetailDrawer.vue';
import DataIssueRemediationModals from '@/modules/history/data-issues/components/DataIssueRemediationModals.vue';
import DataIssuesProcessingState from '@/modules/history/data-issues/components/DataIssuesProcessingState.vue';
import DataIssuesTable from '@/modules/history/data-issues/components/DataIssuesTable.vue';
import DataIssueSummaryBar from '@/modules/history/data-issues/components/DataIssueSummaryBar.vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import { DataIssuesPnlScopeKeys } from '@/modules/history/data-issues/data-issue-filter-keys';
import DataIssuesView from '@/modules/history/data-issues/DataIssuesView.vue';
import { formatUtcRangeLabel } from '@/modules/history/pnl/pnl-period';
import { usePnlReviewStore } from '@/modules/history/pnl/use-pnl-review-store';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import NoDataScreen from '@/modules/shell/components/NoDataScreen.vue';

/**
 * Backs the mocked composables with plain values a case sets before it mounts the view.
 *
 * @remarks
 * The mock factories snapshot these into refs at mount time, so writing one afterwards does not
 * reach the mounted view.
 */
interface MockState {
  baselineTotal: number;
  detectFailure?: NamedFailure;
  error?: RequestFailure;
  filters: Record<string, unknown>;
  healthError?: DataIssueError;
  healthFailed: boolean;
  isHealthCurrent: boolean;
  isLoading: boolean;
  isWaitingForProcessing: boolean;
  profileOpen?: number;
  processingStatus: DataIssuesProcessingSnapshot;
  rows: DataIssue[];
  summaryFailed: boolean;
}

function defaultProcessingStatus(): DataIssuesProcessingSnapshot {
  return {
    active: false,
    failed: false,
    hasCompletedFirstPass: true,
    notStarted: false,
    pendingDecodingCount: 0,
  };
}

const { currentRoute, pushRoute, replaceRoute } = await vi.hoisted(async () => {
  const { ref: vueRef } = await import('vue');
  const route = vueRef<{ query: LocationQuery }>({ query: {} });
  const push = vi.fn();
  const replace = vi.fn<(location: { query: LocationQuery }) => Promise<void>>().mockImplementation(async ({ query }) => {
    route.value = { query };
  });
  return { currentRoute: route, pushRoute: push, replaceRoute: replace };
});

vi.mock('vue-router', () => ({
  useRouter: (): Record<string, unknown> => ({
    currentRoute,
    push: pushRoute,
    replace: replaceRoute,
  }),
}));

const state = vi.hoisted((): MockState => ({
  baselineTotal: 0,
  filters: {},
  healthFailed: false,
  isHealthCurrent: true,
  isLoading: false,
  isWaitingForProcessing: false,
  processingStatus: {
    active: false,
    failed: false,
    hasCompletedFirstPass: true,
    notStarted: false,
    pendingDecodingCount: 0,
  },
  rows: [],
  summaryFailed: false,
}));

interface Collection {
  data: DataIssue[];
  found: number;
  limit: number;
  missingCostBasisSummary?: MissingCostBasisSummary;
  numUnpricedEvents?: number;
  total: number;
}

interface Table {
  collection?: Ref<Collection>;
  dismissInlinePanels?: Mock;
  isLoading?: Ref<boolean>;
  refetch?: Mock;
}

/** Filled in when the view mounts, so a test can drive the table and observe its reloads. */
const table = vi.hoisted((): Table => ({}));

function mounted<T>(value: T | undefined): T {
  if (value === undefined)
    throw new Error('the view has not been mounted yet');
  return value;
}

function collectionOf(rows: DataIssue[]): Collection {
  return { data: rows, found: rows.length, limit: 10, total: rows.length };
}

vi.mock('@/modules/core/table/use-server-table', () => ({
  routeWhen: (): { mode: 'route' } => ({ mode: 'route' }),
  useServerTable: (options?: { params?: ParamSource[] }): Record<string, unknown> => {
    for (const source of options?.params ?? [])
      source.fromQuery?.(get(currentRoute).query);
    table.collection = ref(collectionOf(state.rows));
    table.isLoading = ref(state.isLoading);
    table.refetch = vi.fn().mockResolvedValue(undefined);
    return {
      collection: table.collection,
      error: shallowRef(state.error),
      filter: ref(state.filters),
      isLoading: table.isLoading,
      markUserIntent: vi.fn(),
      pagination: ref({}),
      refetch: table.refetch,
      setFilter: vi.fn(),
    };
  },
}));

/* The account pill's options are fetched from the backend when the bar is built, which this spec
   neither stubs nor asserts on, so without this every mount made a real request. */
vi.mock('@/modules/history/use-history-data-fetching', () => ({
  useHistoryDataFetching: (): Record<string, unknown> => ({
    fetchAssociatedLocations: vi.fn().mockResolvedValue(undefined),
    fetchLocationLabels: vi.fn().mockResolvedValue(undefined),
  }),
}));

const spies = vi.hoisted(() => ({
  detect: vi.fn<() => Promise<DetectionResult>>(),
  dismiss: vi.fn<(id: number) => Promise<unknown>>(),
  predictSpam: vi.fn<(tokens: SpamPredictionToken[]) => Promise<SpamPredictionResponse>>(),
  processNow: vi.fn<() => Promise<void>>(),
  refreshHealth: vi.fn<() => Promise<void>>(),
  runRemediation: vi.fn<() => Promise<void>>(),
}));

vi.mock(import('@/modules/assets/api/use-asset-spam-prediction-api'), async importOriginal => ({
  ...await importOriginal(),
  useAssetSpamPredictionApi: (): { predictSpam: typeof spies.predictSpam } => ({ predictSpam: spies.predictSpam }),
}));

vi.mock('@/modules/assets/spam/use-spam-token-trust', async () => ({
  useSpamTokenTrust: (await import('@test/utils/mocks/spam-token-trust')).createSpamTokenTrustMock().useSpamTokenTrust,
}));

vi.mock('@/modules/history/data-issues/use-data-issues', () => ({
  useDataIssues: (): Record<string, unknown> => ({
    dismiss: spies.dismiss,
    fetchData: vi.fn(),
    fetchIssue: vi.fn(),
    reopen: vi.fn(),
    resolveManually: vi.fn(),
    retry: vi.fn(),
  }),
}));

interface RemediationMock {
  hasModalOpen?: Ref<boolean>;
  options?: UseDataIssueRemediationActionsOptions;
}

const remediation = vi.hoisted((): RemediationMock => ({}));

vi.mock('@/modules/history/data-issues/use-data-issue-remediation-actions', () => ({
  useDataIssueRemediationActions: (_reload: unknown, options?: UseDataIssueRemediationActionsOptions): Record<string, unknown> => {
    const hasModalOpen = ref<boolean>(false);
    remediation.hasModalOpen = hasModalOpen;
    remediation.options = options;
    return {
      actionFailure: options?.failureSlot?.failure ?? ref<NamedFailure>(),
      activeRequest: ref(undefined),
      busy: ref(false),
      clearSucceeded: vi.fn(),
      hasModalOpen,
      modelEventForm: ref(undefined),
      modelMatchingOpen: ref(false),
      modelPriceUpdate: ref(undefined),
      modelSubModalOpen: ref(false),
      runRemediation: spies.runRemediation,
      succeededRequest: ref(undefined),
    };
  },
}));

vi.mock('@/modules/history/data-issues/use-data-issues-detection', () => ({
  useDataIssuesDetection: (): Record<string, unknown> => ({
    detect: spies.detect,
    detectFailure: shallowRef(state.detectFailure),
    detecting: ref(false),
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-summary', () => ({
  useDataIssuesSummary: (): Record<string, unknown> => {
    table.dismissInlinePanels = vi.fn();
    return {
      actionableCount: ref(0),
      baselineTotal: ref(state.baselineTotal),
      confirmedCount: ref(0),
      counts: ref({ open: 0 }),
      dismissInlinePanels: table.dismissInlinePanels,
      refreshSummary: vi.fn().mockResolvedValue(undefined),
      summaryFailed: ref(state.summaryFailed),
    };
  },
}));

vi.mock('@/modules/history/data-issues/use-data-issues-health', () => ({
  useDataIssuesHealth: (): Record<string, unknown> => ({
    healthError: shallowRef(state.healthError),
    healthFailed: ref(state.healthFailed),
    isHealthCurrent: ref(state.isHealthCurrent),
    isWaitingForProcessing: ref(state.isWaitingForProcessing),
    processingStatus: ref(state.processingStatus),
    processNow: spies.processNow,
    profileOpen: ref(state.profileOpen),
    refreshHealth: spies.refreshHealth,
  }),
}));

function createIssue(id: number, issueState: IssueState): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: null,
    groupIdentifier: null,
    id,
    kind: IssueKind.NEGATIVE_BALANCE,
    location: 'ethereum',
    locationLabel: '0x0000000000000000000000000000000000000001',
    payload: {},
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: issueState,
    tsEnd: 1710000000,
    tsStart: 1710000000,
  };
}

async function createWrapper(mainPage = true): Promise<VueWrapper<InstanceType<typeof DataIssuesView>>> {
  const wrapper = mount(DataIssuesView, {
    global: {
      plugins: [createPinia()],
      stubs: {
        DataIssueDetailDrawer: true,
        DataIssueRemediationModals: true,
        DataIssuesProcessingState: true,
        DataIssuesTable: true,
        DataIssuesTabs: true,
        DataIssueSummaryBar: true,
        NoDataScreen: true,
        PillFilterBar: true,
        ResolveManuallyDialog: true,
        RuiAlert: RuiAlertStub,
        TablePageLayout: { template: '<div><slot /></div>' },
      },
    },
    props: {
      mainPage,
    },
  });
  await flushPromises();
  return wrapper;
}

describe('data-issues view empty states', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    spies.predictSpam.mockResolvedValue({});
    spies.processNow.mockResolvedValue(undefined);
    spies.refreshHealth.mockResolvedValue(undefined);
    state.baselineTotal = 0;
    state.detectFailure = undefined;
    state.error = undefined;
    state.filters = {};
    state.healthError = undefined;
    state.healthFailed = false;
    state.isHealthCurrent = true;
    state.isLoading = false;
    state.isWaitingForProcessing = false;
    state.processingStatus = defaultProcessingStatus();
    state.rows = [];
    state.summaryFailed = false;
  });

  it('should withhold empty counts until the health read settles', async () => {
    let finish = (): void => {};
    spies.refreshHealth.mockReturnValueOnce(new Promise<void>((resolve) => {
      finish = resolve;
    }));
    const wrapper = await createWrapper();
    expect(wrapper.find('[data-testid=data-issues-checking]').exists()).toBe(true);
    expect(wrapper.findComponent(DataIssueSummaryBar).exists()).toBe(false);
    expect(wrapper.findComponent(DataIssuesTable).exists()).toBe(false);
    finish();
    await flushPromises();
    expect(wrapper.findComponent(NoDataScreen).exists()).toBe(true);
  });

  it('should show the table, not the all-clear screen, when counting the issues failed', async () => {
    state.baselineTotal = 0;
    state.summaryFailed = true;
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(NoDataScreen).exists()).toBe(false);
    expect(wrapper.findComponent(DataIssuesTable).exists()).toBe(true);
  });

  it('should show the table, not the all-clear screen, when reading the issues failed', async () => {
    state.baselineTotal = 0;
    state.error = RequestFailed({ cause: undefined, message: 'backend is down' });
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(NoDataScreen).exists()).toBe(false);
    expect(wrapper.findComponent(DataIssuesTable).exists()).toBe(true);
  });

  it('should show the reassuring all-clear screen when no issues exist at all', async () => {
    state.baselineTotal = 0;
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(NoDataScreen).exists()).toBe(true);
    expect(wrapper.findComponent(DataIssuesTable).exists()).toBe(false);
  });

  it('should keep the all-clear screen (not flash the table) while an empty inbox is refreshing', async () => {
    state.baselineTotal = 0;
    state.isLoading = true;
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(NoDataScreen).exists()).toBe(true);
    expect(wrapper.findComponent(DataIssuesTable).exists()).toBe(false);
  });

  it('should show the table (not the all-clear screen) once any issue exists', async () => {
    state.baselineTotal = 4;
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(NoDataScreen).exists()).toBe(false);
    expect(wrapper.findComponent(DataIssuesTable).exists()).toBe(true);
  });

  it('should use the "no match" empty copy when filters are active but the list is empty', async () => {
    state.baselineTotal = 4;
    state.rows = [];
    state.filters = { state: ['open'] };
    const wrapper = await createWrapper();

    const table = wrapper.findComponent(DataIssuesTable);
    expect(table.props('emptyDescription')).toBe('data_issues.empty.filtered');
    expect(table.props('showClearFilters')).toBe(true);
  });

  it('should use the "none" empty copy when there are no active filters', async () => {
    state.baselineTotal = 4;
    state.rows = [];
    state.filters = {};
    const wrapper = await createWrapper();

    const table = wrapper.findComponent(DataIssuesTable);
    expect(table.props('emptyDescription')).toBe('data_issues.empty.none');
    expect(table.props('showClearFilters')).toBe(false);
  });

  it('should show waiting for history processing before the first pass instead of affirming health', async () => {
    state.baselineTotal = 0;
    state.isHealthCurrent = false;
    state.isWaitingForProcessing = true;
    state.processingStatus = { ...defaultProcessingStatus(), hasCompletedFirstPass: false };
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(NoDataScreen).exists()).toBe(false);
    expect(wrapper.findComponent(DataIssuesTable).exists()).toBe(false);
    const processing = wrapper.findComponent(DataIssuesProcessingState);
    expect(processing.exists()).toBe(true);
    expect(processing.props('variant')).toBe('screen');
    expect(processing.props('status')).toStrictEqual(state.processingStatus);

    processing.vm.$emit('process');
    expect(spies.processNow).toHaveBeenCalledOnce();
  });

  it('should show waiting progress during an active pass with zero issues and never affirm health', async () => {
    state.baselineTotal = 0;
    state.isHealthCurrent = false;
    state.isWaitingForProcessing = true;
    state.processingStatus = {
      ...defaultProcessingStatus(),
      active: true,
      hasCompletedFirstPass: false,
      progress: { current: 100, total: 500 },
    };
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(NoDataScreen).exists()).toBe(false);
    const processing = wrapper.findComponent(DataIssuesProcessingState);
    expect(processing.exists()).toBe(true);
    expect(processing.props('variant')).toBe('screen');
    expect(processing.props('status')).toMatchObject({ active: true, progress: { current: 100, total: 500 } });
  });

  it('should show the waiting screen with failure state after a failed pass instead of affirming health', async () => {
    state.baselineTotal = 0;
    state.isHealthCurrent = false;
    state.isWaitingForProcessing = true;
    state.processingStatus = {
      ...defaultProcessingStatus(),
      failed: true,
      failure: 'processing crashed',
      hasCompletedFirstPass: false,
    };
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(NoDataScreen).exists()).toBe(false);
    const processing = wrapper.findComponent(DataIssuesProcessingState);
    expect(processing.exists()).toBe(true);
    expect(processing.props('status')).toMatchObject({ failed: true, failure: 'processing crashed' });
  });

  it('should show a health failure strip and refuse all clear when checking health fails', async () => {
    state.baselineTotal = 0;
    state.isHealthCurrent = false;
    state.healthFailed = true;
    state.healthError = { cause: new Error('health down'), message: 'health down', type: 'network' };
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(NoDataScreen).exists()).toBe(false);
    const strip = wrapper.find('[data-testid="data-issues-health-failure"]');
    expect(strip.exists()).toBe(true);
    expect(strip.text()).toContain('data_issues.health.error');
    expect(wrapper.findComponent(DataIssueSummaryBar).props('ready')).toBe(false);
  });

  it('should preserve loaded rows when counting issues fails during processing', async () => {
    state.rows = [createIssue(1, IssueState.OPEN)];
    state.summaryFailed = true;
    state.isHealthCurrent = false;
    state.isWaitingForProcessing = true;
    const wrapper = await createWrapper();

    expect(wrapper.getComponent(DataIssuesTable).props('rows')).toEqual(state.rows);
    expect(wrapper.getComponent(DataIssuesProcessingState).props('variant')).toBe('banner');
  });

  it('should keep existing issues visible with an inline banner during later refreshes and prevent summary all-clear', async () => {
    state.baselineTotal = 3;
    state.rows = [createIssue(1, IssueState.OPEN)];
    state.isHealthCurrent = false;
    state.isWaitingForProcessing = true;
    state.processingStatus = { ...defaultProcessingStatus(), active: true, hasCompletedFirstPass: true };
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(NoDataScreen).exists()).toBe(false);
    expect(wrapper.findComponent(DataIssuesTable).exists()).toBe(true);
    expect(wrapper.findComponent(DataIssueSummaryBar).props('ready')).toBe(false);
    const banner = wrapper.findComponent(DataIssuesProcessingState);
    expect(banner.exists()).toBe(true);
    expect(banner.props('variant')).toBe('banner');
  });
});

describe('data-issues view failures', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setActivePinia(createPinia());
    state.baselineTotal = 4;
    state.detectFailure = undefined;
    state.error = undefined;
    state.filters = {};
    state.healthError = undefined;
    state.healthFailed = false;
    state.isHealthCurrent = true;
    state.isLoading = false;
    state.isWaitingForProcessing = false;
    state.processingStatus = defaultProcessingStatus();
    state.rows = [];
    state.summaryFailed = false;
    spies.detect.mockResolvedValue({ cancelled: false, conflict: false, success: true });
    spies.refreshHealth.mockResolvedValue(undefined);
  });

  it('should name a failed balance check on the page, with a retry that checks again', async () => {
    state.detectFailure = { failure: new Error('still processing'), title: 'data_issues.detect.error' };
    const wrapper = await createWrapper();

    const strip = wrapper.find('[data-testid="data-issues-detect-failure"]');
    expect(strip.text()).toContain('data_issues.detect.error');
    expect(strip.text()).toContain('still processing');

    await strip.find('[data-testid="failure-strip-retry"]').trigger('click');
    expect(spies.detect).toHaveBeenCalledOnce();
  });

  it('should name no balance check failure while there is none', async () => {
    const wrapper = await createWrapper();

    expect(wrapper.find('[data-testid="data-issues-detect-failure"]').exists()).toBe(false);
  });

  it('should name a failed row dismiss above the table without a retry, and keep it from a drawer with no issue open', async () => {
    spies.dismiss.mockResolvedValue(err({ cause: new Error('nope'), message: 'nope', type: 'conflict' }));
    const wrapper = await createWrapper();

    wrapper.findComponent(DataIssuesTable).vm.$emit('dismiss', { id: 5 });
    await flushPromises();

    const strip = wrapper.find('[data-testid="data-issues-action-failure"]');
    expect(strip.text()).toContain('data_issues.action.dismiss.error');
    expect(strip.text()).toContain('nope');
    expect(strip.find('[data-testid="failure-strip-retry"]').exists()).toBe(false);
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('failure')).toBeUndefined();
  });

  it('should scope remediation failures to the failed issue, clear them on close or switch, and unmask footer failures', async () => {
    const issue1 = createIssue(1, IssueState.OPEN);
    const issue2 = createIssue(2, IssueState.OPEN);
    state.rows = [issue1, issue2];
    spies.dismiss.mockResolvedValue(err({ cause: new Error('dismiss failed'), message: 'dismiss failed', type: 'conflict' }));
    const wrapper = await createWrapper();
    const failureSlot = mounted(remediation.options).failureSlot;

    wrapper.findComponent(DataIssuesTable).vm.$emit('open', issue1);
    await nextTick();

    failureSlot?.report(99, 'remediation.error', new Error('remediation boom'));
    await nextTick();
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('failure')).toBeUndefined();

    failureSlot?.report(1, 'remediation.error', new Error('remediation boom'));
    await nextTick();

    expect(wrapper.findComponent(DataIssueDetailDrawer).props('failure')).toMatchObject({ title: 'remediation.error' });

    // Switching to another issue must not leak issue 1's remediation failure.
    wrapper.findComponent(DataIssuesTable).vm.$emit('open', issue2);
    await nextTick();
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('failure')).toBeUndefined();

    // Closing the drawer clears remediation failure so it does not leak onto the page strip.
    failureSlot?.report(2, 'remediation.error', new Error('remediation boom'));
    await nextTick();
    wrapper.findComponent(DataIssueDetailDrawer).vm.$emit('update:modelValue', false);
    await nextTick();
    expect(wrapper.find('[data-testid="data-issues-action-failure"]').exists()).toBe(false);

    // Starting a footer action clears remediation failure so the footer error is surfaced unmasked.
    wrapper.findComponent(DataIssuesTable).vm.$emit('open', issue2);
    await nextTick();
    failureSlot?.report(2, 'remediation.error', new Error('stale remediation'));
    await nextTick();

    wrapper.findComponent(DataIssueDetailDrawer).vm.$emit('dismiss', 2);
    await flushPromises();

    expect(wrapper.findComponent(DataIssueDetailDrawer).props('failure')).toMatchObject({
      failure: { message: 'dismiss failed' },
      title: 'data_issues.action.dismiss.error',
    });
  });

  it('should update or close the drawer on inline remediation callbacks and keep the drawer stateless while resolve dialog is open', async () => {
    const issue = createIssue(11, IssueState.OPEN);
    state.rows = [issue];
    const wrapper = await createWrapper();

    wrapper.findComponent(DataIssuesTable).vm.$emit('open', issue);
    await nextTick();
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('modelValue')).toBe(true);
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('modalOpen')).toBe(false);

    // Opening ResolveManuallyDialog marks the drawer modalOpen so it stays stateless.
    wrapper.findComponent(DataIssueDetailDrawer).vm.$emit('resolve', 11);
    await nextTick();
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('modalOpen')).toBe(true);

    // Updating the issue in place updates the selected issue while keeping the drawer open.
    const remediating = createIssue(11, IssueState.AUTO_REMEDIATING);
    mounted(remediation.options).onIssueUpdated?.(remediating);
    await nextTick();
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('issue')).toStrictEqual(remediating);
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('modelValue')).toBe(true);

    // Resolving the issue via inline disposition updates it and closes the drawer.
    const resolved = createIssue(11, IssueState.RESOLVED);
    mounted(remediation.options).onIssueResolved?.(resolved);
    await nextTick();
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('issue')).toStrictEqual(resolved);
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('modelValue')).toBe(false);

    // Navigating via edit_event closes the drawer before pushing the route.
    wrapper.findComponent(DataIssuesTable).vm.$emit('open', issue);
    await nextTick();
    await mounted(remediation.options).onNavigate?.({ name: '/history/events/', query: {} });
    await nextTick();
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('modelValue')).toBe(false);
  });
});

describe('data-issues view loading and polling', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setActivePinia(createPinia());
    // `flushPromises` waits on `setImmediate`, so only the timers the view schedules are faked.
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
    spies.predictSpam.mockResolvedValue({});
    spies.refreshHealth.mockResolvedValue(undefined);
    state.baselineTotal = 4;
    state.detectFailure = undefined;
    state.error = undefined;
    state.filters = {};
    state.healthError = undefined;
    state.healthFailed = false;
    state.isHealthCurrent = true;
    state.isLoading = false;
    state.isWaitingForProcessing = false;
    state.processingStatus = defaultProcessingStatus();
    state.rows = [createIssue(1, IssueState.OPEN)];
    state.summaryFailed = false;
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('should keep the loading indicator up for 500 ms when a load finishes sooner', async () => {
    const wrapper = await createWrapper();
    const isLoading = mounted(table.isLoading);
    const loadingShown = (): boolean | undefined => wrapper.findComponent(DataIssuesTable).props('loading');
    expect(loadingShown()).toBe(false);

    isLoading.value = true;
    await nextTick();
    expect(loadingShown()).toBe(true);

    await vi.advanceTimersByTimeAsync(100);
    isLoading.value = false;
    await nextTick();
    expect(loadingShown()).toBe(true);

    await vi.advanceTimersByTimeAsync(399);
    expect(loadingShown()).toBe(true);

    await vi.advanceTimersByTimeAsync(1);
    expect(loadingShown()).toBe(false);
  });

  it('should refetch every 10 s while rows remediate, and stop once none do', async () => {
    await createWrapper();
    const refetch = mounted(table.refetch);
    const collection = mounted(table.collection);
    expect(refetch).toHaveBeenCalledOnce();
    refetch.mockClear();

    collection.value = collectionOf([createIssue(1, IssueState.AUTO_REMEDIATING)]);
    await nextTick();

    await vi.advanceTimersByTimeAsync(9_999);
    expect(refetch).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(refetch).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(refetch).toHaveBeenCalledTimes(2);

    collection.value = collectionOf([createIssue(1, IssueState.OPEN)]);
    await nextTick();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(refetch).toHaveBeenCalledTimes(2);
  });

  it('should dismiss the inline panels when shown as the main page', async () => {
    await createWrapper();

    expect(mounted(table.dismissInlinePanels)).toHaveBeenCalledOnce();
  });

  it('should leave the inline panels alone when embedded', async () => {
    await createWrapper(false);

    expect(mounted(table.dismissInlinePanels)).not.toHaveBeenCalled();
  });
});

describe('data-issues view spam estimates', () => {
  const token = 'eip155:1/erc20:0x1111111111111111111111111111111111111111';
  const prediction: SpamPrediction = {
    flagged: true,
    modelReasons: [],
    observedSignals: [],
    spamProbability: 0.93,
    threshold: 0.5,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    setActivePinia(createPinia());
    beginSession();
    state.baselineTotal = 1;
    state.detectFailure = undefined;
    state.error = undefined;
    state.filters = {};
    state.healthError = undefined;
    state.healthFailed = false;
    state.isHealthCurrent = true;
    state.isLoading = false;
    state.isWaitingForProcessing = false;
    state.processingStatus = defaultProcessingStatus();
    state.summaryFailed = false;
    spies.refreshHealth.mockResolvedValue(undefined);
    state.rows = [{
      asset: token,
      autoRemediationAttempts: [],
      createdAt: 1710000100,
      eventIdentifier: null,
      groupIdentifier: null,
      id: 10,
      kind: IssueKind.NEGATIVE_BALANCE,
      location: 'ethereum',
      locationLabel: '0x0000000000000000000000000000000000000001',
      payload: {},
      protocol: null,
      resolvedAt: null,
      severity: IssueSeverity.WARNING,
      state: IssueState.OPEN,
      tsEnd: 1710000000,
      tsStart: 1710000000,
    }];
    spies.predictSpam.mockResolvedValue({ [token]: prediction });
  });

  afterEach(() => {
    endSession();
  });

  it('should pass page spam assessments to the table and selected drawer without re-fetching on row open', async () => {
    const wrapper = await createWrapper();
    const expected = { prediction, status: 'ready' };

    expect(spies.predictSpam).toHaveBeenCalledExactlyOnceWith([{ identifier: token }]);
    expect(wrapper.findComponent(DataIssuesTable).props('spamAssessments')).toStrictEqual({ [token]: expected });

    wrapper.findComponent(DataIssuesTable).vm.$emit('open', state.rows[0]);
    await flushPromises();

    expect(spies.predictSpam).toHaveBeenCalledOnce();
    expect(wrapper.findComponent(DataIssueDetailDrawer).props('spamAssessment')).toStrictEqual(expected);
    expect(wrapper.findComponent(DataIssuesTable).props('spamUnavailable')).toBe(false);
  });

  it('should mark spam predictions unavailable on the table when prediction fails', async () => {
    spies.predictSpam.mockRejectedValueOnce(new Error('colibri unavailable'));
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(DataIssuesTable).props('spamUnavailable')).toBe(true);
  });
});

describe('data-issues view PnL report scope banner', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setActivePinia(createPinia());
    set(currentRoute, { query: {} });
    state.baselineTotal = 2;
    state.detectFailure = undefined;
    state.error = undefined;
    state.filters = {};
    state.healthError = undefined;
    state.healthFailed = false;
    state.isHealthCurrent = true;
    state.isLoading = false;
    state.isWaitingForProcessing = false;
    state.profileOpen = 424;
    state.processingStatus = defaultProcessingStatus();
    state.rows = [createIssue(1, IssueState.OPEN)];
    state.summaryFailed = false;
    spies.refreshHealth.mockResolvedValue(undefined);
    spies.predictSpam.mockResolvedValue({});
  });

  it('should show cost basis groups and their shared history in the report banner', async () => {
    state.filters = { kind: [IssueKind.MISSING_COST_BASIS] };
    set(currentRoute, { query: { pnlReportScope: 'true' } });
    const wrapper = await createWrapper();
    set(mounted(table.collection), {
      ...collectionOf(state.rows),
      found: 4,
      missingCostBasisSummary: { groups: [], groupsCount: 2 },
      total: 4,
    });
    await nextTick();

    const banner = wrapper.get('[data-testid="data-issues-pnl-scope-banner"]');
    expect(banner.text()).toContain('data_issues.pnl_scope.cost_basis::4');
    expect(banner.text()).toContain('data_issues.pnl_scope.cost_basis_across::2');
    expect(banner.text()).toContain('data_issues.pnl_scope.cost_basis_relationship');
  });

  it('should lead with matches across all pages, distinguish excluded events and profile counts and restore the inbox on clearing scope', async () => {
    state.filters = { kind: [IssueKind.MISSING_PRICE] };
    set(currentRoute, {
      query: {
        kind: IssueKind.MISSING_PRICE,
        [DataIssuesPnlScopeKeys.END]: '1704067199',
        [DataIssuesPnlScopeKeys.SCOPE]: 'true',
        [DataIssuesPnlScopeKeys.START]: '1672531200',
      },
    });
    const wrapper = await createWrapper();
    set(mounted(table.collection), { ...collectionOf(state.rows), found: 14, numUnpricedEvents: 9, total: 14 });
    await nextTick();

    const banner = wrapper.get('[data-testid="data-issues-pnl-scope-banner"]');
    expect(banner.get('[data-testid="data-issues-matching-count"]').text()).toBe('data_issues.pnl_scope.prices::14');
    expect(banner.text()).toContain('data_issues.pnl_scope.unpriced::9');
    expect(banner.text()).toContain('data_issues.pnl_scope.profile_open::424');
    expect(banner.text()).toContain('data_issues.pnl_scope.description_range');
    expect(banner.text()).toContain(formatUtcRangeLabel(1672531200, 1704067199, 'en'));
    expect(wrapper.findComponent(DataIssueSummaryBar).exists()).toBe(false);
    expect(wrapper.getComponent(DataIssuesTable).props()).toMatchObject({ report: { pricesOnly: true } });

    await wrapper.get('[data-testid="data-issues-clear-pnl-scope"]').trigger('click');
    await flushPromises();

    expect(wrapper.find('[data-testid="data-issues-pnl-scope-banner"]').exists()).toBe(false);
    expect(wrapper.findComponent(DataIssueSummaryBar).exists()).toBe(true);
    expect(wrapper.getComponent(DataIssuesTable).props('report')).toBeUndefined();
  });

  it('should allow correcting the selected price, refresh issues and processing, and return to the same quarter even after the last issue clears', async () => {
    const price = { ...createIssue(4, IssueState.OPEN), kind: IssueKind.MISSING_PRICE };
    state.filters = { kind: [IssueKind.MISSING_PRICE] };
    state.rows = [price];
    state.baselineTotal = 0;
    state.profileOpen = 0;
    set(currentRoute, { query: { pnlFromTimestamp: '1640995200', pnlReportScope: 'true', pnlToTimestamp: '1648771199' } });
    const wrapper = await createWrapper();
    const refetch = mounted(table.refetch);
    refetch.mockClear();
    spies.refreshHealth.mockClear();
    wrapper.getComponent(DataIssuesTable).vm.$emit('set-price', price);
    expect(spies.runRemediation).toHaveBeenCalledExactlyOnceWith({ action: 'set_manual_price', issue: price });
    expect(refetch).not.toHaveBeenCalled();

    wrapper.getComponent(DataIssueRemediationModals).vm.$emit('saved');
    await flushPromises();
    expect(refetch).toHaveBeenCalledOnce();
    expect(spies.refreshHealth).toHaveBeenCalledOnce();
    set(mounted(table.collection), { ...collectionOf([]), numUnpricedEvents: 0 });
    await nextTick();

    expect(wrapper.text()).toContain('data_issues.pnl_scope.prices::0');
    expect(wrapper.text()).toContain('data_issues.pnl_scope.unpriced::0');
    await wrapper.get('[data-testid="data-issues-back-to-report"]').trigger('click');
    expect(pushRoute).toHaveBeenCalledExactlyOnceWith({ name: '/history/pnl/', query: { quarter: 'Q1', year: '2022' } });
  });

  it('should keep a failed review from claiming no matches or a healthy profile', async () => {
    state.filters = { kind: IssueKind.MISSING_PRICE };
    state.error = RequestFailed({ cause: undefined, message: 'unavailable' });
    state.summaryFailed = true;
    state.rows = [];
    set(currentRoute, { query: { pnlReportScope: 'true' } });
    const wrapper = await createWrapper();
    const banner = wrapper.get('[data-testid="data-issues-pnl-scope-banner"]');
    expect(banner.get('[data-testid="data-issues-matching-count"]').text()).toBe('data_issues.pnl_scope.title');
    expect(banner.text()).not.toContain('data_issues.pnl_scope.unpriced');
    expect(banner.text()).not.toContain('data_issues.pnl_scope.profile_open');
    expect(wrapper.getComponent(DataIssuesTable).props('report')?.pricesOnly).toBe(true);
  });

  it('should reveal processing after saving from the drawer and preserve a custom selection even when its dates match a quarter', async () => {
    const price = { ...createIssue(4, IssueState.OPEN), kind: IssueKind.MISSING_PRICE };
    state.filters = { kind: [IssueKind.MISSING_PRICE] };
    state.rows = [price];
    state.isWaitingForProcessing = true;
    state.processingStatus = { ...defaultProcessingStatus(), costBasisPending: true };
    set(currentRoute, { query: { pnlFromTimestamp: '1640995200', pnlReportScope: 'true', pnlToTimestamp: '1648771199' } });
    const wrapper = await createWrapper();
    usePnlReviewStore().startReview(makePnlSummary(), {
      customEnd: 1648771199,
      customStart: 1640995200,
      quarter: Quarter.ALL,
      year: 'custom',
    }, false);
    wrapper.getComponent(DataIssuesTable).vm.$emit('open', price);
    const modals = wrapper.getComponent(DataIssueRemediationModals);
    modals.vm.$emit('update:priceUpdate', { asset: 'ETH', timestamp: price.tsEnd });
    await nextTick();
    expect(wrapper.getComponent(DataIssueDetailDrawer).props('modelValue')).toBe(true);

    modals.vm.$emit('saved');
    await flushPromises();
    expect(wrapper.getComponent(DataIssueDetailDrawer).props('modelValue')).toBe(false);
    wrapper.getComponent(DataIssuesProcessingState).vm.$emit('process');
    expect(spies.processNow).toHaveBeenCalledOnce();
    await wrapper.get('[data-testid="data-issues-back-to-report"]').trigger('click');
    expect(pushRoute).toHaveBeenCalledExactlyOnceWith({ name: '/history/pnl/', query: { from: '1640995200', to: '1648771199', year: 'custom' } });
  });

  it.each([
    [{}, { year: 'all-time' }],
    [{ pnlEventFilters: JSON.stringify({ counterparties: ['gas'] }) }, { counterparties: ['gas'], year: 'all-time' }],
    [{ pnlEventFilters: JSON.stringify({ locationLabels: ['Day, two'] }) }, { exactLocationLabels: ['Day, two'], year: 'all-time' }],
    [{ pnlFromTimestamp: '1672531200', pnlToTimestamp: '1704067199' }, { year: '2023' }],
    [{ pnlFromTimestamp: '1640995201', pnlToTimestamp: '1648771198' }, { from: '1640995201', to: '1648771198', year: 'custom' }],
    [{ pnlToTimestamp: '1648771199' }, { to: '1648771199', year: 'custom' }],
  ])('should restore the matching period from a saved review link with bounds %o', async (bounds, expected) => {
    set(currentRoute, { query: { ...bounds, pnlReportScope: 'true' } });
    const wrapper = await createWrapper();
    expect(wrapper.text()).toContain('data_issues.pnl_scope.issues::1');
    expect(wrapper.text()).not.toContain('data_issues.pnl_scope.unpriced');
    await wrapper.get('[data-testid="data-issues-back-to-report"]').trigger('click');
    expect(pushRoute).toHaveBeenCalledExactlyOnceWith({ name: '/history/pnl/', query: expected });
  });

  it('should show the all-time description when scoped without timestamp bounds and hide when unscoped', async () => {
    set(currentRoute, {
      query: { [DataIssuesPnlScopeKeys.SCOPE]: 'true' },
    });
    const scopedWrapper = await createWrapper();
    const banner = scopedWrapper.get('[data-testid="data-issues-pnl-scope-banner"]');
    expect(banner.text()).toContain('data_issues.pnl_scope.description_all_time');

    set(currentRoute, { query: {} });
    const unscopedWrapper = await createWrapper();
    expect(unscopedWrapper.find('[data-testid="data-issues-pnl-scope-banner"]').exists()).toBe(false);
  });
});
