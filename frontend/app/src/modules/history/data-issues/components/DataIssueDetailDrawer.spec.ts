import type { SpamAssessment } from '@/modules/assets/spam/use-spam-assessments';
import type { useHistoryEventsApi } from '@/modules/history/api/events/use-history-events-api';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { useHistoryEventMappings } from '@/modules/history/events/mapping/use-history-event-mappings';
import type { HistoryEventEntryWithMeta } from '@/modules/history/events/schemas';
import { bigNumberify } from '@rotki/common';
import { createDecodingComparison } from '@test/fixtures/decoding-comparison';
import { createMock } from '@test/utils/create-mock';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h, nextTick, type VNode } from 'vue';
import SpamAssessmentHint from '@/modules/assets/spam/SpamAssessmentHint.vue';
import DataIssueDetailContent from '@/modules/history/data-issues/components/DataIssueDetailContent.vue';
import DataIssueDetailDrawer from '@/modules/history/data-issues/components/DataIssueDetailDrawer.vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import { createRuiPlugin } from '@/plugins/rui';

const push = vi.fn();
const fetchHistoryEvents = vi.fn<ReturnType<typeof useHistoryEventsApi>['fetchHistoryEvents']>();

vi.mock('vue-router', () => ({
  useRouter: (): Record<string, unknown> => ({ push }),
}));

vi.mock('@/modules/history/api/events/use-history-events-api', () => ({
  useHistoryEventsApi: (): Pick<ReturnType<typeof useHistoryEventsApi>, 'fetchHistoryEvents'> => ({ fetchHistoryEvents }),
}));

vi.mock('@/modules/history/events/mapping/use-history-event-mappings', () => ({
  useHistoryEventMappings: (): Pick<ReturnType<typeof useHistoryEventMappings>, 'getHistoryEventTypeName' | 'getHistoryEventSubTypeName'> => ({
    getHistoryEventSubTypeName: type => type,
    getHistoryEventTypeName: type => type,
  }),
}));

vi.mock('@/modules/assets/spam/use-spam-token-trust', () => ({
  useSpamTokenTrust: (): object => ({
    isMarkedAsSpam: (): boolean => false,
    isTrustedForSpamDisplay: (): boolean => false,
  }),
}));

const DrawerStub = defineComponent({
  props: { modelValue: { default: false, type: Boolean }, stateless: Boolean },
  setup(_, { slots }): () => VNode {
    return () => h('div', slots.default?.());
  },
});

function createIssue(overrides: Partial<DataIssue> = {}): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: 123,
    groupIdentifier: 'grp-1',
    id: 1,
    kind: IssueKind.NEGATIVE_BALANCE,
    location: 'ethereum',
    locationLabel: '0x0000000000000000000000000000000000000001',
    payload: {
      derivedBalanceBeforeEvent: '5',
      eventIdentifier: 123,
      inMemoryNegativeAmount: '-2',
    },
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    tsEnd: 1710000000,
    tsStart: 1710000000,
    ...overrides,
  };
}

function createWrapper(
  issue?: DataIssue,
  spamAssessment?: SpamAssessment,
  attachTo?: HTMLElement,
): VueWrapper<InstanceType<typeof DataIssueDetailDrawer>> {
  return mount(DataIssueDetailDrawer, {
    attachTo,
    global: {
      plugins: [createPinia(), createRuiPlugin({})],
      stubs: {
        AssetDetails: true,
        CounterpartyDisplay: true,
        DataIssueBalanceDivergence: true,
        DataIssueBalanceMismatchSummary: true,
        DataIssueDescription: true,
        DataIssueDetectedTime: true,
        DataIssueKindChip: true,
        DataIssueNegativeBalanceSummary: true,
        DataIssueRemediationTimeline: true,
        DataIssueStateChip: true,
        DateDisplay: true,
        HistoryEventAccount: true,
        LocationDisplay: true,
        RuiNavigationDrawer: DrawerStub,
        SpamAssessmentHint: true,
        ValueDisplay: true,
      },
    },
    props: {
      issue,
      modelValue: true,
      spamAssessment,
    },
  });
}

describe('dataIssueDetailDrawer', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
  });

  afterEach(() => vi.useRealTimers());

  it('should focus a price review and return to its opener on Escape without closing a child editor', async () => {
    const opener = document.createElement('button');
    document.body.append(opener);
    try {
      opener.focus();
      const wrapper = createWrapper(createIssue({
        kind: IssueKind.MISSING_PRICE,
        missingPriceImpact: { affectedEventIds: [123], affectedEventsCount: 1, direct: true },
      }), undefined, document.body);
      await nextTick();
      const drawer = wrapper.get('[data-testid="data-issue-detail-content"]');
      expect(drawer.element.contains(document.activeElement)).toBe(true);
      await wrapper.setProps({ modalOpen: true });
      await drawer.trigger('keydown', { key: 'Escape' });
      expect(wrapper.emitted('update:modelValue')).toBeUndefined();
      await wrapper.setProps({ modalOpen: false });
      await drawer.trigger('keydown', { key: 'Escape' });
      expect(wrapper.emitted('update:modelValue')).toEqual([[false]]);
      await wrapper.setProps({ modelValue: false });
      expect(document.activeElement).toBe(opener);
    }
    finally {
      opener.remove();
    }
  });

  it('should pass the issue to the divergence section and close when navigating to a checkpoint', async () => {
    const issue = createIssue();
    const wrapper = createWrapper(issue);
    const divergence = wrapper.findComponent({ name: 'DataIssueBalanceDivergence' });
    expect(divergence.props('issue')).toEqual(issue);
    divergence.vm.$emit('navigate');
    await nextTick();
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual([false]);
  });

  it('should lay out a balance mismatch as values instead of its sentence', () => {
    const wrapper = createWrapper(createIssue({
      kind: IssueKind.CURRENT_BALANCE_MISMATCH,
      payload: { delta: '-0.01', derivedBalance: '0.1', latestEventIdentifier: 5, observedBalance: '0.09', queriedAtTs: 1 },
    }));

    const summary = wrapper.findComponent({ name: 'DataIssueBalanceMismatchSummary' });
    expect(summary.props('derived').toString()).toBe('0.1');
    expect(summary.props('observed').toString()).toBe('0.09');
    expect(summary.props('delta').toString()).toBe('-0.01');
    expect(summary.props('accruedInterest')).toBeUndefined();
    expect(summary.props('asset')).toBe('ETH');
    expect(wrapper.findComponent({ name: 'DataIssueDescription' }).exists()).toBe(false);
  });

  it('should forward accrued interest to the balance mismatch summary when present', () => {
    const wrapper = createWrapper(createIssue({
      kind: IssueKind.CURRENT_BALANCE_MISMATCH,
      payload: {
        accruedInterest: '5',
        delta: '50',
        derivedBalance: '100',
        latestEventIdentifier: 5,
        observedBalance: '155',
        queriedAtTs: 1,
      },
    }));

    const summary = wrapper.findComponent({ name: 'DataIssueBalanceMismatchSummary' });
    expect(summary.props('accruedInterest').toString()).toBe('5');
    expect(summary.props('delta').toString()).toBe('50');
  });

  it('should collapse the remediation section to one line when nothing has been attempted', () => {
    const wrapper = createWrapper(createIssue());

    expect(wrapper.get('[data-testid="data-issue-no-attempts"]').text()).toBe('data_issues.detail.no_attempts');
    expect(wrapper.findComponent({ name: 'DataIssueRemediationTimeline' }).exists()).toBe(false);
    expect(wrapper.text()).not.toContain('data_issues.detail.remediation_history');
  });

  it('should lay out a negative balance as the balance before and after its event', () => {
    const wrapper = createWrapper(createIssue({
      payload: { derivedBalanceBeforeEvent: '5', eventIdentifier: 123, inMemoryNegativeAmount: '-2', reason: 'untracked_exchange' },
    }));

    const summary = wrapper.findComponent({ name: 'DataIssueNegativeBalanceSummary' });
    expect(summary.props('before').toString()).toBe('5');
    expect(summary.props('after').toString()).toBe('-2');
    expect(summary.props('untrackedExchange')).toBe(true);
    expect(summary.props('asset')).toBe('ETH');
    expect(wrapper.findComponent({ name: 'DataIssueDescription' }).exists()).toBe(false);
  });

  it('should keep the sentence for any other kind of issue', () => {
    const wrapper = createWrapper(createIssue({
      kind: IssueKind.UNMATCHED_BRIDGE,
      payload: { direction: 'deposit', eventIdentifier: 123, groupIdentifier: 'grp-1' },
    }));

    expect(wrapper.findComponent({ name: 'DataIssueDescription' }).exists()).toBe(true);
    expect(wrapper.findComponent({ name: 'DataIssueBalanceMismatchSummary' }).exists()).toBe(false);
    expect(wrapper.findComponent({ name: 'DataIssueNegativeBalanceSummary' }).exists()).toBe(false);
  });

  it('should render a related-event link for an issue that carries an event identifier', () => {
    const wrapper = createWrapper(createIssue());

    expect(wrapper.find('[data-testid="data-issue-related-event"]').exists()).toBe(true);
  });

  it('should not render a related-event link when the payload has no event identifier', () => {
    const wrapper = createWrapper(createIssue({ kind: IssueKind.CURRENT_BALANCE_MISMATCH, payload: {} }));

    expect(wrapper.find('[data-testid="data-issue-related-event"]').exists()).toBe(false);
  });

  it('should close the drawer and navigate to the related event on click', async () => {
    const wrapper = createWrapper(createIssue());

    await wrapper.find('[data-testid="data-issue-related-event"]').trigger('click');

    expect(wrapper.emitted('update:modelValue')?.at(-1)).toStrictEqual([false]);
    expect(push).toHaveBeenCalledWith(expect.objectContaining({
      query: expect.objectContaining({
        highlightedNegativeBalanceEvent: '123',
        targetGroupIdentifier: 'grp-1',
      }),
    }));
  });

  it('should keep the drawer and review open when interacting with the teleported dialog', async () => {
    vi.useFakeTimers();
    const transaction = createDecodingComparison();
    const unchanged = transaction.savedEvents[0];
    assert(unchanged);
    const comparison = {
      ...transaction,
      savedEvents: [...transaction.savedEvents, { ...unchanged, sequenceIndex: 2 }],
      decodedEvents: [...transaction.decodedEvents, { ...unchanged, sequenceIndex: 2 }],
    };
    const wrapper = mount(DataIssueDetailDrawer, {
      attachTo: document.body,
      global: {
        plugins: [createRuiPlugin({})],
        stubs: {
          AssetDetails: true,
          CounterpartyDisplay: true,
          DataIssueBalanceDivergence: true,
          DataIssueDescription: true,
          DataIssueKindChip: true,
          DataIssueNegativeBalanceSummary: true,
          DataIssueStateChip: true,
          DateDisplay: true,
          HistoryEventAccount: true,
          LocationDisplay: true,
          HashLink: true,
          DataIssueComparisonEvent: { props: ['diff'], template: '<li data-testid="review-event">{{ diff.status }}</li>' },
        },
      },
      props: {
        issue: createIssue({ autoRemediationAttempts: [{ strategy: 'redecode_customized_transactions', transactions: [comparison] }] }),
        modelValue: true,
      },
    });
    await nextTick();
    const openButton = document.querySelector<HTMLButtonElement>('[data-testid="data-issue-review-open"]');
    assert(openButton);
    openButton.click();
    await vi.advanceTimersByTimeAsync(1);
    const toggle = document.querySelector<HTMLButtonElement>('[data-testid="data-issue-diff-toggle-unchanged"]');
    assert(toggle);
    toggle.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
    toggle.click();
    await vi.advanceTimersByTimeAsync(300);
    expect(document.querySelectorAll('[data-testid="review-event"]')).toHaveLength(2);
    expect(wrapper.emitted('update:modelValue')).toBeUndefined();
    const transactionButton = document.querySelector<HTMLButtonElement>('[data-testid="data-issue-review-transaction-open"]');
    assert(transactionButton);
    transactionButton.click();
    await nextTick();
    expect(push).toHaveBeenCalledWith({
      name: '/history/events/',
      query: { targetGroupIdentifier: 'different-transaction' },
    });
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual([false]);
  });

  it('should navigate to the mismatch group before closing and label both dates', async () => {
    const wrapper = createWrapper(createIssue({
      eventIdentifier: null,
      groupIdentifier: 'later-page',
      kind: IssueKind.CURRENT_BALANCE_MISMATCH,
      payload: { delta: '1', derivedBalance: '2', latestEventIdentifier: 174, observedBalance: '3', queriedAtTs: 1798015111 },
      tsEnd: 1798015111000,
      tsStart: 1774742400000,
    }));
    let completeNavigation!: () => void;
    const navigation = new Promise<void>((resolve) => {
      completeNavigation = resolve;
    });
    push.mockReturnValueOnce(navigation);
    await wrapper.get('[data-testid="data-issue-related-event"]').trigger('click');
    expect(push).toHaveBeenCalledWith(expect.objectContaining({
      query: expect.objectContaining({ highlightedGroupIdentifier: 'later-page', targetGroupIdentifier: 'later-page' }),
    }));
    expect(wrapper.emitted('update:modelValue')).toBeUndefined();
    completeNavigation();
    await flushPromises();
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual([false]);
    expect(wrapper.get('[data-testid="data-issue-event-date"]').getComponent({ name: 'DateDisplay' }).props('timestamp')).toBe(1774742400000);
    expect(wrapper.get('[data-testid="data-issue-observation-date"]').getComponent({ name: 'DateDisplay' }).props('timestamp')).toBe(1798015111000);
  });

  it('should show the affected event time separately from detection time', () => {
    const wrapper = createWrapper(createIssue({ createdAt: 1710000100, tsEnd: 1710000000000 }));
    const date = wrapper.get('[data-testid="data-issue-event-date"]').findComponent({ name: 'DateDisplay' });
    expect(date.props()).toMatchObject({ milliseconds: true, timestamp: 1710000000000 });
  });

  it('should explain a directly excluded price without fetching the same event twice', () => {
    const wrapper = createWrapper(createIssue({
      kind: IssueKind.MISSING_PRICE,
      missingPriceImpact: { affectedEventIds: [123], affectedEventsCount: 1, direct: true },
    }));

    expect(wrapper.get('[data-testid="data-issue-price-events"]').text()).toContain('data_issues.price_impact.excluded');
    expect(fetchHistoryEvents).not.toHaveBeenCalled();
  });

  it('should open the cost basis of an exact dependent event, skipping other legs in the same group', async () => {
    const event = (identifier: number): HistoryEventEntryWithMeta => createMock<HistoryEventEntryWithMeta>({
      entry: { amount: bigNumberify('0.4'), asset: 'ETH', eventType: 'trade', groupIdentifier: 'g-32', identifier, timestamp: 1710000000000 },
    });
    fetchHistoryEvents.mockResolvedValueOnce({
      entries: [[event(32), event(33)]],
      entriesFound: 1,
      entriesLimit: -1,
      entriesTotal: 1,
    });
    const wrapper = createWrapper(createIssue({
      kind: IssueKind.MISSING_PRICE,
      missingPriceImpact: { affectedEventIds: [123, 32, 34], affectedEventsCount: 5, direct: true },
    }));
    await flushPromises();

    expect(fetchHistoryEvents).toHaveBeenCalledExactlyOnceWith({
      aggregateByGroupIds: false,
      identifiers: ['32', '34'],
      limit: -1,
      offset: 0,
    });
    const section = wrapper.get('[data-testid="data-issue-price-events"]');
    expect(section.text()).toContain('data_issues.price_impact.excluded');
    expect(section.text()).toContain('data_issues.price_impact.dependents::4');
    expect(section.text()).toContain('data_issues.price_impact.partial::1, 4');
    const links = section.findAll('[data-testid="data-issue-open-dependent"]');
    expect(links).toHaveLength(1);
    expect(links[0].text()).toBe('data_issues.detail.open_event::32');
    await links[0].trigger('click');
    expect(push).toHaveBeenCalledExactlyOnceWith({
      name: '/history/events/',
      query: {
        highlightedIssueKind: IssueKind.MISSING_PRICE,
        highlightedNegativeBalanceEvent: '32',
        overlay: 'cost_basis',
        targetGroupIdentifier: 'g-32',
      },
    });
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual([false]);
  });

  it('should retain the correction action when fetching related events fails and recover on retry', async () => {
    fetchHistoryEvents.mockRejectedValueOnce(new Error('history unavailable'));
    const wrapper = createWrapper(createIssue({
      kind: IssueKind.MISSING_PRICE,
      missingPriceImpact: { affectedEventIds: [17], affectedEventsCount: 1, direct: false },
    }));
    await flushPromises();

    const section = wrapper.get('[data-testid="data-issue-price-events"]');
    expect(section.text()).toContain('data_issues.price_impact.dependents::1');
    expect(section.text()).not.toContain('data_issues.price_impact.excluded');
    expect(section.text()).toContain('data_issues.price_impact.load_error');
    expect(section.text()).toContain('history unavailable');
    expect(wrapper.get('[data-testid="data-issue-inline-set_manual_price"]').attributes('disabled')).toBeUndefined();
    fetchHistoryEvents.mockResolvedValueOnce({ entries: [], entriesFound: 0, entriesLimit: -1, entriesTotal: 0 });
    await section.get('[data-testid="failure-strip-retry"]').trigger('click');
    await flushPromises();

    expect(fetchHistoryEvents).toHaveBeenCalledTimes(2);
    expect(section.text()).not.toContain('history unavailable');
    expect(section.text()).toContain('data_issues.price_impact.partial::0, 1');
  });

  it('should offer a retry instead of a zero-of-N partial message when loading related events is cancelled', async () => {
    const abortError = new DOMException('Aborted', 'AbortError');
    fetchHistoryEvents.mockRejectedValueOnce(abortError);
    const wrapper = createWrapper(createIssue({
      kind: IssueKind.MISSING_PRICE,
      missingPriceImpact: { affectedEventIds: [17], affectedEventsCount: 1, direct: false },
    }));
    await flushPromises();

    const section = wrapper.get('[data-testid="data-issue-price-events"]');
    expect(section.text()).not.toContain('data_issues.price_impact.partial');
    const retry = section.get('[data-testid="data-issue-retry-dependents"]');
    fetchHistoryEvents.mockResolvedValueOnce({
      entries: [[createMock<HistoryEventEntryWithMeta>({
        entry: { amount: bigNumberify('1'), asset: 'ETH', eventType: 'spend', groupIdentifier: 'g-17', identifier: 17, timestamp: 1700000000000 },
      })]],
      entriesFound: 1,
      entriesLimit: -1,
      entriesTotal: 1,
    });
    await retry.trigger('click');
    await flushPromises();

    expect(fetchHistoryEvents).toHaveBeenCalledTimes(2);
    expect(section.find('[data-testid="data-issue-open-dependent"]').exists()).toBe(true);
  });

  it('should show the resolution note when the payload carries a string note', () => {
    const wrapper = createWrapper(createIssue({
      payload: { resolution: { note: 'fixed by hand' } },
      state: IssueState.RESOLVED,
    }));

    expect(wrapper.text()).toContain('fixed by hand');
  });

  it('should ignore a non-string resolution note', () => {
    const wrapper = createWrapper(createIssue({
      payload: { resolution: { note: 42 } },
      state: IssueState.RESOLVED,
    }));

    expect(wrapper.text()).not.toContain('data_issues.detail.resolution_note');
  });

  it('should not render a resolution note section when there is no resolution', () => {
    const wrapper = createWrapper(createIssue({ payload: {}, state: IssueState.OPEN }));

    expect(wrapper.text()).not.toContain('data_issues.detail.resolution_note');
  });

  it('should emit resolve with the issue id from the footer', async () => {
    const wrapper = createWrapper(createIssue({ id: 8 }));

    await wrapper.find('[data-testid="data-issue-detail-resolve"]').trigger('click');

    expect(wrapper.emitted('resolve')?.[0]).toStrictEqual([8]);
  });

  it('should ask in place of the footer buttons before a dismiss, emitting nothing until confirmed', async () => {
    const wrapper = createWrapper(createIssue({ id: 8 }));

    await wrapper.find('[data-testid="data-issue-detail-dismiss"]').trigger('click');

    expect(wrapper.find('[data-testid="inline-confirm"]').text()).toContain('data_issues.action.dismiss.confirm.message');
    expect(wrapper.find('[data-testid="data-issue-detail-resolve"]').exists()).toBe(false);
    expect(wrapper.emitted('dismiss')).toBeUndefined();
  });

  it('should emit dismiss with the issue id once confirmed, and bring the buttons back', async () => {
    const wrapper = createWrapper(createIssue({ id: 8 }));

    await wrapper.find('[data-testid="data-issue-detail-dismiss"]').trigger('click');
    await wrapper.find('[data-testid="inline-confirm-accept"]').trigger('click');

    expect(wrapper.emitted('dismiss')?.[0]).toStrictEqual([8]);
    expect(wrapper.find('[data-testid="data-issue-detail-dismiss"]').exists()).toBe(true);
  });

  it('should drop the question without dismissing when cancelled', async () => {
    const wrapper = createWrapper(createIssue({ id: 8 }));

    await wrapper.find('[data-testid="data-issue-detail-dismiss"]').trigger('click');
    await wrapper.find('[data-testid="inline-confirm-cancel"]').trigger('click');

    expect(wrapper.emitted('dismiss')).toBeUndefined();
    expect(wrapper.find('[data-testid="inline-confirm"]').exists()).toBe(false);
  });

  it('should name the failed action it is handed, without a retry of its own', async () => {
    const wrapper = createWrapper(createIssue({ id: 8 }));
    await wrapper.setProps({ failure: { failure: new Error('conflict'), title: 'data_issues.action.retry.error' } });

    const strip = wrapper.find('[data-testid="data-issue-detail-failure"]');
    expect(strip.text()).toContain('data_issues.action.retry.error');
    expect(strip.text()).toContain('conflict');
    expect(strip.find('[data-testid="failure-strip-retry"]').exists()).toBe(false);
  });

  it('should keep the retry action visible and disabled while remediation is running', () => {
    const wrapper = createWrapper(createIssue({
      kind: IssueKind.REBASING_TOKEN,
      state: IssueState.AUTO_REMEDIATING,
    }));
    const retry = wrapper.find('[data-testid="data-issue-detail-retry"]');

    expect(retry.exists()).toBe(true);
    expect(retry.attributes('disabled')).toBeDefined();
  });

  it('should keep the drawer open for clicks and Escape in the spam popover', async () => {
    const wrapper = createWrapper(createIssue());
    const detail = wrapper.getComponent(DataIssueDetailContent);
    const drawer = wrapper.getComponent(DrawerStub);

    detail.vm.$emit('update:spamOpen', true);
    await nextTick();
    expect(drawer.props('stateless')).toBe(true);
    await detail.trigger('keydown', { key: 'Escape' });
    expect(wrapper.emitted('update:modelValue')).toBeUndefined();

    detail.vm.$emit('update:spamOpen', false);
    await nextTick();
    expect(drawer.props('stateless')).toBe(false);
  });

  it('should show the spam estimate in the subject bar in quiet mode for ready or unsupported assessments', () => {
    const assessment: SpamAssessment = {
      prediction: {
        flagged: true,
        modelReasons: [],
        observedSignals: [],
        spamProbability: 0.88,
        threshold: 0.5,
      },
      status: 'ready',
    };
    const wrapper = createWrapper(createIssue({ asset: 'eip155:1/erc20:0x1111' }), assessment);

    expect(wrapper.find('[data-testid="data-issue-spam-estimate"]').text()).toContain('spam_estimate.label');
    expect(wrapper.findComponent(SpamAssessmentHint).props('assessment')).toStrictEqual(assessment);
    expect(wrapper.findComponent(SpamAssessmentHint).props('quiet')).toBe(true);

    const unsupportedWrapper = createWrapper(createIssue({ asset: 'eip155:1/erc20:0x1111' }), { status: 'unsupported' });
    expect(unsupportedWrapper.find('[data-testid="data-issue-spam-estimate"]').exists()).toBe(true);
  });

  it.each<SpamAssessment>([
    { status: 'loading' },
    { status: 'unavailable' },
  ])('should hide the spam estimate label when assessment status is $status', (assessment) => {
    const wrapper = createWrapper(createIssue({ asset: 'eip155:1/erc20:0x1111' }), assessment);

    expect(wrapper.find('[data-testid="data-issue-spam-estimate"]').exists()).toBe(false);
  });

  it('should omit the spam estimate in the subject bar when no assessment is provided', () => {
    const wrapper = createWrapper(createIssue({ asset: 'ETH' }));

    expect(wrapper.find('[data-testid="data-issue-spam-estimate"]').exists()).toBe(false);
  });

  it('should render the manual confirmation audit section and emit reopen for confirmed issues', async () => {
    const wrapper = createWrapper(createIssue({
      id: 9,
      kind: IssueKind.MISSING_COST_BASIS,
      payload: {
        coveredAmount: '0',
        eventIdentifier: 123,
        fallbackBasis: '0',
        groupIdentifier: 'grp-1',
        requestedAmount: '2',
        resolution: { disposition: 'confirm_zero_basis', manual: true, note: 'airdropped' },
        uncoveredAmount: '2',
      },
      resolvedAt: 1710000500,
      state: IssueState.RESOLVED,
    }));

    expect(wrapper.find('[data-testid="data-issue-confirmed-audit"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="data-issue-confirmed-disposition"]').text()).toBe('data_issues.disposition.confirm_zero_basis');
    expect(wrapper.find('[data-testid="data-issue-confirmed-audit"]').text()).toContain('airdropped');

    await wrapper.find('[data-testid="data-issue-detail-reopen"]').trigger('click');
    expect(wrapper.emitted('reopen')?.[0]).toStrictEqual([9]);
  });

  it('should not show the reopen button while an issue is still open', () => {
    const wrapper = createWrapper(createIssue({ state: IssueState.OPEN }));

    expect(wrapper.find('[data-testid="data-issue-detail-reopen"]').exists()).toBe(false);
  });

  it('should not duplicate Match in history or footer Retry in the unmatched exchange transfer drawer', () => {
    const wrapper = createWrapper(createIssue({
      eventIdentifier: 40,
      kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
      payload: { amount: '500', eventIdentifier: 40, groupIdentifier: 'g-4', subtype: 'spend' },
      state: IssueState.OPEN,
    }));

    expect(wrapper.find('[data-testid="data-issue-inline-auto_match_exchange_transfer"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="data-issue-inline-match_transfer"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="data-issue-related-event"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="data-issue-detail-retry"]').exists()).toBe(false);
  });

  it('should render recorded payload entries for unknown kinds while omitting resolution metadata', () => {
    const wrapper = createWrapper(createIssue({
      kind: 'tracked_address_transfer',
      payload: {
        fromAddress: '0x1234',
        metadata: { hop: 2 },
        resolution: { note: 'handled' },
        txCount: 3,
      },
    }));

    const payloadList = wrapper.get('[data-testid="data-issue-fallback-payload"]');
    expect(payloadList.text()).toContain('From address');
    expect(payloadList.text()).toContain('0x1234');
    expect(payloadList.text()).toContain('Metadata');
    expect(payloadList.text()).toContain('{"hop":2}');
    expect(payloadList.text()).toContain('Tx count');
    expect(payloadList.text()).toContain('3');
    expect(payloadList.text()).not.toContain('Resolution');
  });

  it('should omit the fallback payload list when an unknown kind has no displayable payload or when a describer matched', () => {
    const emptyUnknown = createWrapper(createIssue({
      kind: 'tracked_address_transfer',
      payload: { resolution: { note: 'only resolution' } },
    }));
    expect(emptyUnknown.find('[data-testid="data-issue-fallback-payload"]').exists()).toBe(false);

    const knownDescribed = createWrapper(createIssue({
      kind: IssueKind.UNMATCHED_BRIDGE,
      payload: { direction: 'deposit', eventIdentifier: 123, groupIdentifier: 'grp-1' },
    }));
    expect(knownDescribed.find('[data-testid="data-issue-fallback-payload"]').exists()).toBe(false);
  });
});
