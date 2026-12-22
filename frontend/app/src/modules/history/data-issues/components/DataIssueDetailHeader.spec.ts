import type { SpamAssessment } from '@/modules/assets/spam/use-spam-assessments';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { mount, type VueWrapper } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import DataIssueDetailHeader from '@/modules/history/data-issues/components/DataIssueDetailHeader.vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';

const TOKEN = 'eip155:1/erc20:0x1111111111111111111111111111111111111111';

const { markedAssets } = vi.hoisted(() => ({ markedAssets: new Set<string>() }));

vi.mock('@/modules/assets/spam/use-spam-token-trust', () => ({
  useSpamTokenTrust: (): object => ({
    isMarkedAsSpam: (asset?: string | null): boolean => Boolean(asset && markedAssets.has(asset)),
    isTrustedForSpamDisplay: (): boolean => false,
  }),
}));

/** Exposes the ring it is given and renders the title suffix, which the real component draws after the symbol. */
const AssetDetailsStub = {
  name: 'AssetDetails',
  props: { asset: { default: '', type: String }, display: { default: undefined, type: Object } },
  template: '<div data-testid="asset-details" :data-ring="display?.ring"><slot name="title-suffix" /></div>',
};

const SpamLabelStub = {
  name: 'SpamLabel',
  props: { assessment: { default: undefined, type: Object }, marked: { default: false, type: Boolean } },
  template: '<span data-testid="spam-label" />',
};

const flagged: SpamAssessment = {
  prediction: { flagged: true, modelReasons: [], observedSignals: [], spamProbability: 0.97, threshold: 0.5 },
  status: 'ready',
};

const unflagged: SpamAssessment = {
  prediction: { ...flagged.prediction, flagged: false, spamProbability: 0.05 },
  status: 'ready',
};

function createIssue(): DataIssue {
  return {
    asset: TOKEN,
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: null,
    groupIdentifier: 'grp-1',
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
  };
}

function createWrapper(spamAssessment?: SpamAssessment): VueWrapper<InstanceType<typeof DataIssueDetailHeader>> {
  return mount(DataIssueDetailHeader, {
    global: {
      stubs: {
        AssetDetails: AssetDetailsStub,
        CounterpartyDisplay: true,
        DataIssueKindChip: true,
        DataIssueStateChip: true,
        HistoryEventAccount: true,
        LocationDisplay: true,
        RuiButton: true,
        RuiIcon: true,
        SpamAssessmentHint: true,
        SpamLabel: SpamLabelStub,
        TimeAgoDisplay: true,
      },
    },
    props: { issue: createIssue(), spamAssessment },
  });
}

describe('dataIssueDetailHeader', () => {
  beforeEach(() => {
    markedAssets.clear();
  });

  it('should ring the asset amber and label it likely spam when the model flags it', () => {
    const wrapper = createWrapper(flagged);

    expect(wrapper.get('[data-testid=asset-details]').attributes('data-ring')).toBe('warning');
    const label = wrapper.getComponent(SpamLabelStub);
    expect(label.props('assessment')).toStrictEqual(flagged);
    expect(label.props('marked')).toBe(false);
  });

  it('should identify the accounting asset when it differs from the price source', async () => {
    const wrapper = createWrapper();
    expect(wrapper.text()).not.toContain('data_issues.price_impact.grouped_as');
    await wrapper.setProps({ issue: { ...createIssue(), asset: 'ETH2', kind: IssueKind.MISSING_PRICE, priceAsset: 'ETH' } });

    expect(wrapper.text()).toContain('data_issues.price_impact.grouped_as');
    expect(wrapper.getComponent(AssetDetailsStub).props('asset')).toBe('ETH2');
  });

  it('should ring the asset red and label it spam when it is already marked, whatever the model says', () => {
    markedAssets.add(TOKEN);
    const wrapper = createWrapper(unflagged);

    expect(wrapper.get('[data-testid=asset-details]').attributes('data-ring')).toBe('error');
    expect(wrapper.getComponent(SpamLabelStub).props('marked')).toBe(true);
  });

  it.each<[string, SpamAssessment | undefined]>([
    ['an unflagged estimate', unflagged],
    ['no estimate', undefined],
  ])('should show no ring or label for %s', (_, assessment) => {
    const wrapper = createWrapper(assessment);

    expect(wrapper.get('[data-testid=asset-details]').attributes('data-ring')).toBeUndefined();
    expect(wrapper.findComponent(SpamLabelStub).exists()).toBe(false);
  });
});
