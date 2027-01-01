import type { SpamAssessment } from '@/modules/assets/spam/use-spam-assessments';
import type { useAssetInfoRetrieval } from '@/modules/assets/use-asset-info-retrieval';
import type { useSpamAsset } from '@/modules/assets/use-spam-asset';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import DataIssueDetailHeader from '@/modules/history/data-issues/components/DataIssueDetailHeader.vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';

const TOKEN = 'eip155:1/erc20:0x1111111111111111111111111111111111111111';

const { manualBalancesAssets, markAssetsAsSpam, markedAssets, refetchAssetInfo, scrambleData } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return {
    manualBalancesAssets: ref<string[]>([]),
    markAssetsAsSpam: vi.fn<ReturnType<typeof useSpamAsset>['markAssetsAsSpam']>(),
    markedAssets: new Set<string>(),
    refetchAssetInfo: vi.fn<ReturnType<typeof useAssetInfoRetrieval>['refetchAssetInfo']>(),
    scrambleData: ref<boolean>(false),
  };
});

vi.mock('@/modules/settings/use-scramble', () => ({
  useScramble: (): object => ({ scrambleData }),
}));

vi.mock('@/modules/assets/use-spam-asset', () => ({
  useSpamAsset: (): object => ({ markAssetsAsSpam }),
}));

vi.mock('@/modules/balances/manual/use-manual-balance-data', () => ({
  useManualBalanceData: (): object => ({ manualBalancesAssets }),
}));

vi.mock('@/modules/assets/use-asset-info-retrieval', () => ({
  useAssetInfoRetrieval: (): object => ({
    getAssetContractInfo: (): object => ({ address: TOKEN.split(':')[2], location: 'ethereum' }),
    getAssetField: (): string => 'ÙSDC',
    refetchAssetInfo,
  }),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): object => ({ getChainName: (): string => 'Ethereum' }),
}));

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
  template: '<span data-testid="spam-label"><slot name="actions" /></span>',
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
    refetchAssetInfo.mockClear();
    scrambleData.value = false;
    manualBalancesAssets.value = [];
    markAssetsAsSpam.mockReset().mockResolvedValue({ success: true });
  });

  it('should ring the asset amber and label it likely spam when the model flags it', () => {
    const wrapper = createWrapper(flagged);

    expect(wrapper.get('[data-testid=asset-details]').attributes('data-ring')).toBe('warning');
    const label = wrapper.getComponent(SpamLabelStub);
    expect(label.props('assessment')).toStrictEqual(flagged);
    expect(label.props('marked')).toBe(false);
  });

  it.each(['data-issue-mark-spam', 'data-issue-popover-mark-spam'])('should confirm the exact token from %s before marking it', async (id) => {
    const wrapper = createWrapper(flagged);
    await wrapper.get(`[data-testid=${id}]`).trigger('click');

    const confirmation = wrapper.get('[data-testid=inline-confirm]');
    expect(confirmation.text()).toContain('ÙSDC');
    expect(confirmation.text()).toContain('Ethereum · 0x1111111111111111111111111111111111111111');
    expect(markAssetsAsSpam).not.toHaveBeenCalled();

    await confirmation.get('[data-testid=inline-confirm-accept]').trigger('click');
    expect(markAssetsAsSpam).toHaveBeenCalledExactlyOnceWith([TOKEN], { silent: true });
  });

  it('should cancel without marking and drop a pending confirmation when the issue changes', async () => {
    const wrapper = createWrapper(flagged);
    const button = wrapper.get('[data-testid=data-issue-mark-spam]');
    await button.trigger('click');
    await wrapper.get('[data-testid=inline-confirm-cancel]').trigger('click');
    expect(wrapper.find('[data-testid=inline-confirm]').exists()).toBe(false);

    await button.trigger('click');
    expect(wrapper.find('[data-testid=inline-confirm]').exists()).toBe(true);
    await wrapper.setProps({ issue: { ...createIssue(), id: 2 } });
    expect(wrapper.find('[data-testid=inline-confirm]').exists()).toBe(false);
    expect(markAssetsAsSpam).not.toHaveBeenCalled();
  });

  it('should keep a failed confirmation open with its reason and allow a retry', async () => {
    markAssetsAsSpam.mockResolvedValueOnce({ message: 'Backend unavailable', success: false });
    const wrapper = createWrapper(flagged);
    await wrapper.get('[data-testid=data-issue-mark-spam]').trigger('click');
    const confirm = wrapper.get('[data-testid=inline-confirm-accept]');
    await confirm.trigger('click');
    await flushPromises();

    expect(wrapper.get('[role=alert]').text()).toContain('Backend unavailable');
    expect(refetchAssetInfo).not.toHaveBeenCalled();
    await confirm.trigger('click');
    await flushPromises();
    expect(markAssetsAsSpam).toHaveBeenCalledTimes(2);
    expect(refetchAssetInfo).toHaveBeenCalledExactlyOnceWith(TOKEN);
    expect(wrapper.find('[role=alert]').exists()).toBe(false);
  });

  it('should hide the contract and both actions when switching to scrambled data', async () => {
    const wrapper = createWrapper(flagged);
    await wrapper.get('[data-testid=data-issue-mark-spam]').trigger('click');
    expect(wrapper.find('[data-testid=inline-confirm]').exists()).toBe(true);

    scrambleData.value = true;
    await flushPromises();

    expect(wrapper.find('[data-testid=inline-confirm]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=data-issue-mark-spam]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=data-issue-popover-mark-spam]').exists()).toBe(false);
  });

  it('should explain why a manual balance cannot be marked as spam', async () => {
    manualBalancesAssets.value = [TOKEN];
    const wrapper = createWrapper(flagged);
    await wrapper.get('[data-testid=data-issue-mark-spam]').trigger('click');
    await wrapper.get('[data-testid=inline-confirm-accept]').trigger('click');

    expect(wrapper.get('[role=alert]').text()).toBe('data_issues.detail.spam_manual_balance');
    expect(markAssetsAsSpam).not.toHaveBeenCalled();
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
    const wrapper = createWrapper(flagged);

    expect(wrapper.find('[data-testid=data-issue-mark-spam]').exists()).toBe(false);
    expect(wrapper.find('[data-testid=data-issue-popover-mark-spam]').exists()).toBe(false);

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
    expect(wrapper.find('[data-testid=data-issue-mark-spam]').exists()).toBe(false);
  });
});
