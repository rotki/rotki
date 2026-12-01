import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { UseDataIssueRemediationActionsOptions } from '@/modules/history/data-issues/use-data-issue-remediation-actions';
import type { NamedFailure } from '@/modules/shell/components/named-failure';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/core';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, type Mock, vi } from 'vitest';
import { computed, nextTick, type Ref, ref, toValue } from 'vue';
import { RequestFailed, type RequestFailure } from '@/modules/core/api/request-result';
import DataIssueDetailContent from '@/modules/history/data-issues/components/DataIssueDetailContent.vue';
import DataIssuePanelCard from '@/modules/history/data-issues/components/DataIssuePanelCard.vue';
import DataIssuesPanelContent from '@/modules/history/data-issues/components/DataIssuesPanelContent.vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import { useDataIssuesPanelPolling } from '@/modules/history/data-issues/use-data-issues-panel-polling';
import PinnedDetailSheet from '@/modules/shell/pinned/PinnedDetailSheet.vue';

interface MockState {
  error?: RequestFailure;
  hasActiveSelection: boolean;
  issues: DataIssue[];
  loading: boolean;
}

const state = vi.hoisted((): MockState => ({
  hasActiveSelection: false,
  issues: [],
  loading: false,
}));

const clearSelection = vi.hoisted(() => vi.fn().mockResolvedValue(undefined));
const refreshList = vi.hoisted(() => vi.fn().mockResolvedValue(undefined));
const reloadAll = vi.hoisted(() => vi.fn().mockResolvedValue(undefined));
const loadMore = vi.hoisted(() => vi.fn().mockResolvedValue(undefined));

/** Filled in when the component mounts, so a test can flip the list's remediating signal. */
const list = vi.hoisted((): { hasRemediatingRows?: Ref<boolean> } => ({}));

/** The scroll position the list reads, so a test can put the user at the bottom of it. */
const scroll = vi.hoisted((): { arrivedState?: { bottom: boolean; left: boolean; right: boolean; top: boolean } } => ({}));

vi.mock('@vueuse/core', async (importOriginal) => {
  const { reactive } = await import('vue');
  scroll.arrivedState = reactive({ bottom: false, left: false, right: false, top: true });
  return {
    ...await importOriginal<typeof import('@vueuse/core')>(),
    useScroll: (): Record<string, unknown> => ({ arrivedState: scroll.arrivedState }),
  };
});

vi.mock('@/modules/history/data-issues/use-data-issues-panel-list', () => ({
  useDataIssuesPanelList: (): Record<string, unknown> => ({
    error: computed(() => state.error),
    hasRemediatingRows: (list.hasRemediatingRows = ref<boolean>(false)),
    isEmpty: computed(() => state.issues.length === 0),
    loading: computed(() => state.loading),
    loadingMore: computed(() => false),
    loadMore,
    refreshList,
    reloadAll,
    rows: computed(() => state.issues.map(issue => ({
      description: { amounts: {}, messageKey: 'k', shortMessageKey: 'k' },
      eventRoute: undefined,
      issue,
    }))),
  }),
}));

const goToEvent = vi.hoisted(() => vi.fn().mockResolvedValue(undefined));

vi.mock('@/modules/history/data-issues/use-data-issues-panel-selection', () => ({
  useDataIssuesPanelSelection: (): Record<string, unknown> => ({
    activeEventIdentifier: computed(() => undefined),
    clearSelection,
    goToEvent,
    hasActiveSelection: computed(() => state.hasActiveSelection),
    isActiveRow: (): boolean => false,
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues-panel-polling', () => ({
  useDataIssuesPanelPolling: vi.fn(),
}));

interface Actions {
  actionFailure?: Ref<{ id: number; title: string; failure: unknown } | undefined>;
  clearActionFailure?: Mock;
  modelDrawerOpen?: Ref<boolean>;
  modelResolveOpen?: Ref<boolean>;
  modelSelectedIssue?: Ref<DataIssue | undefined>;
  onActionStart?: () => void;
  onResolveRequest: Mock;
  selectedIssueFailure?: Ref<NamedFailure | undefined>;
}

interface RemediationMock {
  actionFailure?: Ref<NamedFailure | undefined>;
  clearFailure?: Mock;
  failedIssueId?: Ref<number | undefined>;
  hasModalOpen?: Ref<boolean>;
  options?: UseDataIssueRemediationActionsOptions;
}

/** Filled in when the component mounts, so a test can drive the detail-action refs. */
const actions = vi.hoisted((): Actions => ({ onResolveRequest: vi.fn() }));
const remediation = vi.hoisted((): RemediationMock => ({}));

function mounted<T>(value: T | undefined): T {
  if (value === undefined)
    throw new Error('the component has not been mounted yet');
  return value;
}

vi.mock('@/modules/history/data-issues/use-data-issue-detail-actions', () => ({
  useDataIssueDetailActions: (_reload: unknown, _issues: unknown, options?: { onActionStart?: () => void }): Record<string, unknown> => {
    actions.actionFailure = ref<{ id: number; title: string; failure: unknown }>();
    actions.clearActionFailure = vi.fn();
    actions.modelDrawerOpen = ref<boolean>(false);
    actions.modelResolveOpen = ref<boolean>(false);
    actions.modelSelectedIssue = ref<DataIssue>();
    actions.onActionStart = options?.onActionStart;
    actions.selectedIssueFailure = ref<NamedFailure>();
    return {
      actionFailure: actions.actionFailure,
      clearActionFailure: actions.clearActionFailure,
      modelActionBusy: ref(false),
      modelDrawerOpen: actions.modelDrawerOpen,
      modelResolveOpen: actions.modelResolveOpen,
      modelSelectedIssue: actions.modelSelectedIssue,
      onDismiss: vi.fn(),
      onReopen: vi.fn(),
      onResolveConfirm: vi.fn(),
      onResolveRequest: actions.onResolveRequest,
      onRetry: vi.fn(),
      openDetail: vi.fn(),
      selectedIssueFailure: actions.selectedIssueFailure,
    };
  },
}));

vi.mock('@/modules/history/data-issues/use-data-issue-remediation-actions', () => ({
  useDataIssueRemediationActions: (_reload: unknown, options?: UseDataIssueRemediationActionsOptions): Record<string, unknown> => {
    const actionFailure = ref<NamedFailure>();
    const failedIssueId = ref<number>();
    const hasModalOpen = ref<boolean>(false);
    const clearFailure = vi.fn(() => {
      actionFailure.value = undefined;
      failedIssueId.value = undefined;
    });
    remediation.actionFailure = actionFailure;
    remediation.clearFailure = clearFailure;
    remediation.failedIssueId = failedIssueId;
    remediation.hasModalOpen = hasModalOpen;
    remediation.options = options;
    return {
      actionFailure,
      busy: ref(false),
      clearFailure,
      failedIssueId,
      hasModalOpen,
      modelEventForm: ref(undefined),
      modelMatchingOpen: ref(false),
      modelPriceUpdate: ref(undefined),
      modelSubModalOpen: ref(false),
      onModalSaved: vi.fn(),
      runRemediation: vi.fn(),
    };
  },
}));

vi.mock('@/modules/history/data-issues/use-data-issue-fields', () => ({
  useDataIssueFields: (): unknown[] => [],
}));

function createIssue(id: number): DataIssue {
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
    state: IssueState.OPEN,
    suggestedActions: [],
    tsEnd: 1710000000,
    tsStart: 1710000000,
  };
}

async function createWrapper(): Promise<VueWrapper<InstanceType<typeof DataIssuesPanelContent>>> {
  const wrapper = mount(DataIssuesPanelContent, {
    global: {
      plugins: [createPinia()],
      stubs: {
        DataIssueDetailContent: true,
        DataIssuePanelCard: true,
        DataIssueRemediationModals: true,
        PillFilterBar: true,
        PinnedDetailSheet: {
          props: ['label', 'modelValue', 'suspended'],
          template: '<div><slot /></div>',
        },
        ResolveManuallyDialog: true,
        RouterLink: { template: '<a><slot /></a>' },
      },
    },
  });
  await flushPromises();
  return wrapper;
}

describe('dataIssuesPanelContent', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setActivePinia(createPinia());
    state.error = undefined;
    state.hasActiveSelection = false;
    state.issues = [];
    state.loading = false;
    if (scroll.arrivedState)
      scroll.arrivedState.bottom = false;
  });

  describe('when the issues could not be loaded', () => {
    const failure = RequestFailed({ cause: undefined, message: 'backend is down' });

    it('should name the failure instead of reporting all clear', async () => {
      state.error = failure;
      const wrapper = await createWrapper();

      expect(wrapper.find('[data-testid=data-issues-panel-error]').text()).toContain('backend is down');
      expect(wrapper.text()).not.toContain('data_issues.empty.all_clear_title');
    });

    it('should load the list again from the retry', async () => {
      state.error = failure;
      const wrapper = await createWrapper();
      refreshList.mockClear();

      await wrapper.find('[data-testid=data-issues-panel-error] button').trigger('click');

      expect(refreshList).toHaveBeenCalledOnce();
    });

    it('should keep the issues it already shows and flag the failed refresh above them', async () => {
      state.error = failure;
      state.issues = [createIssue(1)];
      const wrapper = await createWrapper();

      expect(wrapper.find('[data-testid=data-issues-panel-refresh-error]').text()).toContain('backend is down');
      expect(wrapper.find('[data-testid=data-issues-panel-error]').exists()).toBe(false);
      expect(wrapper.find('[data-testid=data-issues-panel-list]').exists()).toBe(true);
    });
  });

  it('should name a failed card action above the list without a retry', async () => {
    state.issues = [createIssue(1)];
    const wrapper = await createWrapper();

    set(mounted(actions.actionFailure), { failure: new Error('nope'), id: 1, title: 'data_issues.action.dismiss.error' });
    await flushPromises();

    const strip = wrapper.find('[data-testid=data-issues-panel-action-failure]');
    expect(strip.text()).toContain('data_issues.action.dismiss.error');
    expect(strip.text()).toContain('nope');
    expect(strip.find('[data-testid=failure-strip-retry]').exists()).toBe(false);
  });

  it('should leave a failed action to the open detail sheet, which names it itself', async () => {
    state.issues = [createIssue(1)];
    const wrapper = await createWrapper();

    set(mounted(actions.actionFailure), { failure: new Error('nope'), id: 1, title: 'data_issues.action.dismiss.error' });
    set(mounted(actions.modelDrawerOpen), true);
    await flushPromises();

    expect(wrapper.find('[data-testid=data-issues-panel-action-failure]').exists()).toBe(false);
  });

  it('should report all clear only when the load succeeded empty', async () => {
    const wrapper = await createWrapper();

    expect(wrapper.find('[data-testid=data-issues-panel-error]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=data-issues-panel-refresh-error]').exists()).toBe(false);
    expect(wrapper.text()).toContain('data_issues.empty.all_clear_title');
  });

  it('should load the list and the summary on mount', async () => {
    await createWrapper();

    expect(reloadAll).toHaveBeenCalledOnce();
  });

  it('should show the all-clear shield when the inbox is empty and unfiltered', async () => {
    const wrapper = await createWrapper();

    expect(wrapper.text()).toContain('data_issues.empty.all_clear_title');
    expect(wrapper.find('[data-testid=data-issues-panel-list]').exists()).toBe(false);
  });

  it('should show a spinner instead of the shield while the first load runs', async () => {
    state.loading = true;
    const wrapper = await createWrapper();

    expect(wrapper.text()).not.toContain('data_issues.empty.all_clear_title');
  });

  it('should hand each rendered card its issue, the virtualised count reflecting the window rather than the data', async () => {
    state.issues = [createIssue(1), createIssue(2), createIssue(3)];
    const wrapper = await createWrapper();

    expect(wrapper.find('[data-testid=data-issues-panel-list]').exists()).toBe(true);
    const cards = wrapper.findAllComponents(DataIssuePanelCard);
    expect(cards.length).toBeGreaterThan(0);
    expect(cards.map(card => card.props('issue').id)).toStrictEqual(
      state.issues.slice(0, cards.length).map(issue => issue.id),
    );
  });

  it('should not show the all-clear shield once issues exist', async () => {
    state.issues = [createIssue(1)];
    const wrapper = await createWrapper();

    expect(wrapper.text()).not.toContain('data_issues.empty.all_clear_title');
  });

  it('should hide the selection bar when no event is highlighted', async () => {
    const wrapper = await createWrapper();

    expect(wrapper.find('[data-testid=data-issues-panel-active-selection]').exists()).toBe(false);
  });

  it('should show the selection bar while an event is highlighted', async () => {
    state.hasActiveSelection = true;
    const wrapper = await createWrapper();

    expect(wrapper.find('[data-testid=data-issues-panel-active-selection]').exists()).toBe(true);
  });

  it('should clear the highlight from the selection bar', async () => {
    state.hasActiveSelection = true;
    const wrapper = await createWrapper();

    await wrapper.find('[data-testid=data-issues-panel-clear-selection]').trigger('click');

    expect(clearSelection).toHaveBeenCalledOnce();
  });

  it('should select the issue before opening the resolve dialog from a card', async () => {
    state.issues = [createIssue(7)];
    const wrapper = await createWrapper();

    await wrapper.findComponent(DataIssuePanelCard).vm.$emit('resolve', createIssue(7));

    expect(get(mounted(actions.modelSelectedIssue))?.id).toBe(7);
    expect(actions.onResolveRequest).toHaveBeenCalledOnce();
  });

  it('should tell the host drawer when a stacked overlay opens', async () => {
    const wrapper = await createWrapper();
    expect(wrapper.props('subDialogOpen')).toBe(false);

    set(mounted(actions.modelDrawerOpen), true);
    await flushPromises();

    expect(wrapper.emitted('update:subDialogOpen')?.at(-1)).toStrictEqual([true]);
  });

  it('should reload the list when the filters settle', async () => {
    const wrapper = await createWrapper();
    refreshList.mockClear();

    wrapper.findComponent({ name: 'PillFilterBar' }).vm.$emit('update:matches', { asset: 'ETH' });
    await vi.waitFor(() => {
      expect(refreshList).toHaveBeenCalledOnce();
    });
  });

  it('should poll with the remediating-rows signal and the full reload', async () => {
    await createWrapper();

    const polling = vi.mocked(useDataIssuesPanelPolling);
    expect(polling).toHaveBeenCalledOnce();
    const [remediating, reload] = polling.mock.calls[0];
    expect(toValue(remediating)).toBe(false);

    set(mounted(list.hasRemediatingRows), true);
    expect(toValue(remediating)).toBe(true);

    reloadAll.mockClear();
    await reload();
    expect(reloadAll).toHaveBeenCalledOnce();
  });

  it('should load the next page once the user scrolls to the bottom of the list', async () => {
    state.issues = [createIssue(1), createIssue(2), createIssue(3)];
    await createWrapper();
    expect(loadMore).not.toHaveBeenCalled();

    mounted(scroll.arrivedState).bottom = true;
    await nextTick();
    expect(loadMore).toHaveBeenCalledOnce();

    mounted(scroll.arrivedState).bottom = false;
    await nextTick();
    expect(loadMore).toHaveBeenCalledOnce();
  });

  it('should emit close when the view-all link is used', async () => {
    const wrapper = await createWrapper();

    await wrapper.find('[data-testid=data-issues-panel-view-all]').trigger('click');

    expect(wrapper.emitted('close')).toHaveLength(1);
  });

  it('should suspend PinnedDetailSheet while a remediation modal or resolve dialog is open', async () => {
    const wrapper = await createWrapper();

    expect(wrapper.findComponent(PinnedDetailSheet).props('suspended')).toBe(false);

    set(mounted(remediation.hasModalOpen), true);
    await nextTick();
    expect(wrapper.findComponent(PinnedDetailSheet).props('suspended')).toBe(true);

    set(mounted(remediation.hasModalOpen), false);
    set(mounted(actions.modelResolveOpen), true);
    await nextTick();
    expect(wrapper.findComponent(PinnedDetailSheet).props('suspended')).toBe(true);
  });

  it('should sync selected issue and close the sheet on remediation callbacks and scope remediation failures', async () => {
    const issue1 = createIssue(1);
    const issue2 = createIssue(2);
    const wrapper = await createWrapper();

    set(mounted(actions.modelSelectedIssue), issue1);
    set(mounted(actions.modelDrawerOpen), true);
    await nextTick();

    // Scopes remediation failure to failedIssueId and clears on issue switch or detail action start.
    set(mounted(remediation.actionFailure), { failure: new Error('boom'), title: 'remediation.error' });
    set(mounted(remediation.failedIssueId), 1);
    await nextTick();
    expect(wrapper.findComponent(DataIssueDetailContent).props('failure')).toMatchObject({ title: 'remediation.error' });

    set(mounted(actions.modelSelectedIssue), issue2);
    await nextTick();
    expect(wrapper.findComponent(DataIssueDetailContent).props('failure')).toBeUndefined();

    set(mounted(remediation.actionFailure), { failure: new Error('stale'), title: 'remediation.error' });
    set(mounted(remediation.failedIssueId), 2);
    set(mounted(actions.selectedIssueFailure), { failure: new Error('footer'), title: 'footer.error' });
    actions.onActionStart?.();
    await nextTick();
    expect(wrapper.findComponent(DataIssueDetailContent).props('failure')).toMatchObject({ title: 'footer.error' });

    // Inline update / resolve / navigate callbacks drive modelSelectedIssue, modelDrawerOpen, and goToEvent.
    const updated = { ...issue2, state: IssueState.AUTO_REMEDIATING };
    mounted(remediation.options).onIssueUpdated?.(updated);
    expect(get(mounted(actions.modelSelectedIssue))).toStrictEqual(updated);
    expect(get(mounted(actions.modelDrawerOpen))).toBe(true);

    const resolved = { ...issue2, state: IssueState.RESOLVED };
    mounted(remediation.options).onIssueResolved?.(resolved);
    expect(get(mounted(actions.modelSelectedIssue))).toStrictEqual(resolved);
    expect(get(mounted(actions.modelDrawerOpen))).toBe(false);

    set(mounted(actions.modelDrawerOpen), true);
    const target = { name: '/history/events/' as const, query: { asset: 'ETH' } };
    await mounted(remediation.options).onNavigate?.(target);
    expect(get(mounted(actions.modelDrawerOpen))).toBe(false);
    expect(goToEvent).toHaveBeenCalledExactlyOnceWith(target);
  });
});
