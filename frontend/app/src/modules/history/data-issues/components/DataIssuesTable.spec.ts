import type { SpamAssessment } from '@/modules/assets/spam/use-spam-assessments';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent } from 'vue';
import SpamLabel from '@/modules/assets/spam/SpamLabel.vue';
import DataIssuesTable from '@/modules/history/data-issues/components/DataIssuesTable.vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import CounterpartyDisplay from '@/modules/shell/components/display/CounterpartyDisplay.vue';
import { createRuiPlugin } from '@/plugins/rui';

const { markedAssets } = vi.hoisted(() => ({ markedAssets: new Set<string>() }));

vi.mock('@/modules/assets/spam/use-spam-token-trust', () => ({
  useSpamTokenTrust: (): object => ({
    isMarkedAsSpam: (asset?: string | null): boolean => Boolean(asset && markedAssets.has(asset)),
    isTrustedForSpamDisplay: (): boolean => false,
  }),
}));

function createIssue(overrides: Partial<DataIssue> = {}): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: null,
    groupIdentifier: null,
    id: 1,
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
    ...overrides,
  };
}

/** Opens through its activator and renders its content only while open, as the real menu does. */
const RuiMenu = defineComponent({
  emits: ['update:modelValue'],
  props: ['modelValue'],
  template: `<div>
    <slot name="activator" :attrs="{ onClick: () => $emit('update:modelValue', true) }" />
    <div v-if="modelValue"><slot /></div>
  </div>`,
});

/** Renders the slot after the symbol, where the table puts the spam label. */
const AssetDetails = defineComponent({
  name: 'AssetDetails',
  props: ['asset', 'display'],
  template: `<div><slot name="subtitle" /></div>`,
});

function createWrapper(
  rows: DataIssue[],
  spamAssessments?: Record<string, SpamAssessment>,
  spamUnavailable = false,
): VueWrapper<InstanceType<typeof DataIssuesTable>> {
  return mount(DataIssuesTable, {
    global: {
      plugins: [createPinia(), createRuiPlugin({})],
      stubs: {
        AssetDetails,
        CounterpartyDisplay: true,
        DataIssueKindChip: true,
        DataIssueStateChip: true,
        DateDisplay: true,
        HistoryEventAccount: true,
        LocationDisplay: true,
        RuiMenu,
        SpamLabel: true,
      },
    },
    props: {
      emptyDescription: 'empty',
      pagination: { limit: 10, page: 1, total: rows.length },
      rows,
      spamAssessments,
      spamUnavailable,
    },
  });
}

describe('data-issues table', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    markedAssets.clear();
  });

  it('should open the earliest shortfall from a downstream cost basis row', async () => {
    const wrapper = createWrapper([createIssue({
      kind: IssueKind.MISSING_COST_BASIS,
      missingCostBasisContext: {
        balanceMismatch: null,
        balanceStop: null,
        firstShortfall: { eventIdentifier: 45, issueId: 7, timestamp: 1710000000000, uncoveredAmount: null },
        openIssuesCount: 2,
      },
    })]);

    await wrapper.get('[data-testid="data-issue-cost-basis-context-link"]').trigger('click');
    expect(wrapper.emitted('open-issue')).toEqual([[{ issueId: 7, sourceId: 1 }]]);
  });

  it('should use the kind filter for the header and chips even when every row has context', async () => {
    const wrapper = createWrapper([createIssue({
      kind: IssueKind.MISSING_COST_BASIS,
      missingCostBasisContext: {
        balanceMismatch: null,
        balanceStop: null,
        firstShortfall: { eventIdentifier: 45, issueId: 1, timestamp: 1710000000000, uncoveredAmount: null },
        openIssuesCount: 1,
      },
    })]);

    expect(wrapper.text()).toContain('data_issues.headers.kind');
    expect(wrapper.findComponent({ name: 'DataIssueKindChip' }).exists()).toBe(true);
    await wrapper.setProps({ costBasisOnly: true });
    expect(wrapper.text()).toContain('data_issues.headers.context');
    expect(wrapper.findComponent({ name: 'DataIssueKindChip' }).exists()).toBe(false);
  });

  it('should name the protocol under the account of a row that has one', () => {
    const wrapper = createWrapper([createIssue({ id: 1, protocol: 'uniswap-v3' })]);
    const counterparty = wrapper.findComponent(CounterpartyDisplay);

    expect(counterparty.exists()).toBe(true);
    expect(counterparty.props('counterparty')).toBe('uniswap-v3');
  });

  it('should show no counterparty when the protocol is null', () => {
    const wrapper = createWrapper([createIssue({ id: 1, protocol: null })]);

    expect(wrapper.findComponent(CounterpartyDisplay).exists()).toBe(false);
  });

  it('should ask beside a row quick dismiss and forward nothing until confirmed', async () => {
    const wrapper = createWrapper([createIssue({ id: 5, state: IssueState.OPEN })]);

    await wrapper.find('[data-testid="data-issues-panel-dismiss"]').trigger('click');

    expect(wrapper.find('[data-testid="inline-confirm"]').text()).toContain('data_issues.action.dismiss.confirm.message');
    expect(wrapper.emitted('dismiss')).toBeUndefined();
    expect(wrapper.emitted('open')).toBeUndefined();
  });

  it('should forward a row quick dismiss once confirmed', async () => {
    const issue = createIssue({ id: 5, state: IssueState.OPEN });
    const wrapper = createWrapper([issue]);

    await wrapper.find('[data-testid="data-issues-panel-dismiss"]').trigger('click');
    await wrapper.find('[data-testid="inline-confirm-accept"]').trigger('click');

    expect(wrapper.emitted('dismiss')?.[0]?.[0]).toStrictEqual(issue);
  });

  it('should not render a separate spam estimate column', () => {
    const headers = createWrapper([]).findAll('thead th').map(th => th.text());

    expect(headers).not.toContain('spam_estimate.label');
  });

  it('should ring and label flagged estimates as likely spam and marked tokens as spam', () => {
    const flaggedToken = 'eip155:1/erc20:0x1111111111111111111111111111111111111111';
    const cleanToken = 'eip155:1/erc20:0x2222222222222222222222222222222222222222';
    const loadingToken = 'eip155:1/erc20:0x3333333333333333333333333333333333333333';
    const markedToken = 'eip155:1/erc20:0x4444444444444444444444444444444444444444';
    markedAssets.add(markedToken);
    const flagged: SpamAssessment = {
      prediction: {
        flagged: true,
        modelReasons: [],
        observedSignals: [],
        spamProbability: 0.9,
        threshold: 0.5,
      },
      status: 'ready',
    };
    const clean: SpamAssessment = {
      prediction: {
        flagged: false,
        modelReasons: [],
        observedSignals: [],
        spamProbability: 0.1,
        threshold: 0.5,
      },
      status: 'ready',
    };
    const wrapper = createWrapper(
      [
        createIssue({ asset: flaggedToken, id: 1 }),
        createIssue({ asset: cleanToken, id: 2 }),
        createIssue({ asset: loadingToken, id: 3 }),
        createIssue({ asset: 'ETH', id: 4 }),
        createIssue({ asset: null, id: 5 }),
        createIssue({ asset: markedToken, id: 6 }),
      ],
      {
        [cleanToken]: clean,
        [flaggedToken]: flagged,
        [loadingToken]: { status: 'loading' },
      },
    );

    const labels = wrapper.findAllComponents(SpamLabel).map(label => [label.props('assessment'), label.props('marked')]);
    expect(labels).toStrictEqual([
      [flagged, false],
      [undefined, true],
    ]);

    const rings = wrapper.findAllComponents(AssetDetails).map(details => [details.props('asset'), details.props('display')?.ring]);
    expect(rings).toStrictEqual([
      [flaggedToken, 'warning'],
      [cleanToken, undefined],
      [loadingToken, undefined],
      ['ETH', undefined],
      [markedToken, 'error'],
    ]);
  });

  it('should show a calm unavailable notice when spam prediction is unavailable', () => {
    const hidden = createWrapper([], undefined, false);
    expect(hidden.find('[data-testid="data-issues-spam-unavailable"]').exists()).toBe(false);

    const shown = createWrapper([], undefined, true);
    expect(shown.get('[data-testid="data-issues-spam-unavailable"]').text()).toBe('spam_estimate.unavailable_notice');
  });

  it('should emit open when the row action button is clicked', async () => {
    const issue = createIssue({ id: 7 });
    const wrapper = createWrapper([issue]);

    await wrapper.find('[data-testid="data-issues-view-details"]').trigger('click');

    expect(wrapper.emitted('open')?.[0]?.[0]).toStrictEqual(issue);
  });
});
