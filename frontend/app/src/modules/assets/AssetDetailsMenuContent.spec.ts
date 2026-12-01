import type { NftAsset } from '@/modules/assets/nfts';
import type { SpamAssessment } from '@/modules/assets/spam/use-spam-assessments';
import { mount, type VueWrapper } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, type MaybeRefOrGetter, toValue } from 'vue';
import AssetDetailsMenuContent from '@/modules/assets/AssetDetailsMenuContent.vue';
import { EVM_TOKEN } from '@/modules/assets/types';

const TOKEN = 'eip155:1/erc20:0x1111111111111111111111111111111111111111';

const { estimate, ignored } = vi.hoisted(() => {
  const estimate: { requested?: () => string; value?: SpamAssessment } = {};
  return { estimate, ignored: { value: false } };
});

vi.mock('@/modules/assets/spam/use-asset-spam-estimate', () => ({
  useAssetSpamEstimate: (identifier: MaybeRefOrGetter<string>): object => {
    estimate.requested = (): string => toValue(identifier);
    return { assessment: computed(() => (toValue(identifier) ? estimate.value : undefined)) };
  },
}));

vi.mock('@/modules/assets/use-assets-store', () => ({
  useAssetsStore: (): object => ({ useIsAssetIgnored: (): object => computed(() => ignored.value) }),
}));

vi.mock('@/modules/assets/use-asset-info-retrieval', () => ({
  useAssetInfoRetrieval: (): object => ({
    refetchAssetInfo: vi.fn(),
    useAssetContractInfo: (): object => computed(() => undefined),
  }),
}));

vi.mock('@/modules/assets/use-asset-page-navigation', () => ({
  useAssetPageNavigation: (): object => ({ navigateToDetails: vi.fn() }),
}));

vi.mock('@/modules/assets/use-ignored-asset-operations', () => ({
  useIgnoredAssetOperations: (): object => ({ ignoreAsset: vi.fn(), unignoreAsset: vi.fn() }),
}));

vi.mock('@/modules/assets/use-spam-asset', () => ({
  useSpamAsset: (): object => ({ markAssetsAsSpam: vi.fn(), removeAssetFromSpamList: vi.fn() }),
}));

function assessment(flagged: boolean, spamProbability: number): SpamAssessment {
  return { prediction: { flagged, modelReasons: [], observedSignals: [], spamProbability, threshold: 0.84 }, status: 'ready' };
}

function createWrapper(overrides: Partial<NftAsset> = {}, hideActions = false): VueWrapper<InstanceType<typeof AssetDetailsMenuContent>> {
  const asset: NftAsset = { assetType: EVM_TOKEN, identifier: TOKEN, isCustomAsset: false, isSpam: false, name: 'Uniswap Gift', symbol: 'UNIG', ...overrides };
  return mount(AssetDetailsMenuContent, {
    global: { stubs: { HashLink: true, RuiIcon: true } },
    props: { asset, hideActions, iconOnly: false },
  });
}

describe('assetDetailsMenuContent', () => {
  beforeEach(() => {
    estimate.requested = undefined;
    estimate.value = undefined;
    ignored.value = false;
  });

  it.each<[string, SpamAssessment, string, string]>([
    ['amber when the model flags it', assessment(true, 0.926), '93', 'text-rui-warning'],
    ['muted when it does not', assessment(false, 0.05), '5', 'text-rui-text-secondary'],
  ])('should show the estimate next to mark as spam, %s', (_, value, percentage, colour) => {
    estimate.value = value;
    const wrapper = createWrapper();

    const label = wrapper.get('[data-testid=asset-menu-spam-estimate]');
    expect(label.text()).toContain(percentage);
    expect(label.classes()).toContain(colour);
  });

  it('should show nothing while the estimate is not ready', () => {
    estimate.value = { status: 'loading' };

    expect(createWrapper().find('[data-testid=asset-menu-spam-estimate]').exists()).toBe(false);
  });

  it.each<[string, Partial<NftAsset>, boolean, boolean]>([
    ['the token is already spam', { isSpam: true }, false, false],
    ['the token is ignored', {}, true, false],
    ['the asset cannot be marked as spam', { assetType: 'own chain' }, false, false],
    ['the menu hides its actions', {}, false, true],
  ])('should ask for no estimate when %s', (_, overrides, isIgnored, hideActions) => {
    ignored.value = isIgnored;
    estimate.value = assessment(true, 0.93);
    const wrapper = createWrapper(overrides, hideActions);
    expect(estimate.requested?.()).toBe('');
    expect(wrapper.find('[data-testid=asset-menu-spam-estimate]').exists()).toBe(false);
  });
});
