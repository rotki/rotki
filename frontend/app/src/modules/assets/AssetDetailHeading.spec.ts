import type { SpamAssessment } from '@/modules/assets/spam/use-spam-assessments';
import type { AssetWithResolutionStatus } from '@/modules/assets/use-asset-info-retrieval';
import { createMock } from '@test/utils/create-mock';
import { mount, type VueWrapper } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed } from 'vue';
import AssetDetailHeading from '@/modules/assets/AssetDetailHeading.vue';

const { estimate } = vi.hoisted(() => {
  const estimate: { value?: SpamAssessment } = {};
  return { estimate };
});

vi.mock('@/modules/assets/spam/use-asset-spam-estimate', () => ({
  useAssetSpamEstimate: (): object => ({ assessment: computed(() => estimate.value) }),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): object => ({ getChainName: (chain: string): string => chain }),
}));

const IDENTIFIER = 'eip155:1/erc20:0x1111111111111111111111111111111111111111';

/** Renders the popover content inline, so the action inside it can be clicked. */
const SpamLabel = {
  name: 'SpamLabel',
  props: ['assessment', 'marked'],
  template: '<div data-testid="label"><slot name="actions" /></div>',
};

function flagged(): SpamAssessment {
  return { prediction: { flagged: true, modelReasons: [], observedSignals: [], spamProbability: 0.91, threshold: 0.5 }, status: 'ready' };
}

function mountHeading(isSpam = false): VueWrapper<InstanceType<typeof AssetDetailHeading>> {
  const asset = createMock<AssetWithResolutionStatus>({ isSpam, name: 'ETH Gift Rewards', resolved: true, symbol: 'ETHG' });
  return mount(AssetDetailHeading, {
    global: {
      stubs: {
        AssetExternalLinks: true,
        AssetIcon: { name: 'AssetIcon', props: ['identifier', 'size', 'showChain', 'ring'], template: '<div />' },
        HashLink: true,
        SpamLabel,
      },
    },
    props: { asset, contractInfo: undefined, identifier: IDENTIFIER, isCollectionParent: false, isCustomAsset: false },
  });
}

describe('assetDetailHeading', () => {
  beforeEach(() => {
    estimate.value = undefined;
  });

  it('should show no ring or label without a flagged estimate', () => {
    const wrapper = mountHeading();

    expect(wrapper.findComponent({ name: 'AssetIcon' }).props('ring')).toBeUndefined();
    expect(wrapper.find('[data-testid=label]').exists()).toBe(false);
  });

  it('should ring and label a flagged estimate and offer marking it as spam', async () => {
    estimate.value = flagged();
    const wrapper = mountHeading();

    expect(wrapper.findComponent({ name: 'AssetIcon' }).props('ring')).toBe('warning');
    expect(wrapper.findComponent(SpamLabel).props('marked')).toBe(false);

    await wrapper.get('[data-testid=asset-spam-toggle]').trigger('click');
    expect(wrapper.emitted('toggle-spam')).toHaveLength(1);
  });

  it('should ring a token already marked as spam red and label it as spam', () => {
    const wrapper = mountHeading(true);

    expect(wrapper.findComponent({ name: 'AssetIcon' }).props('ring')).toBe('error');
    expect(wrapper.findComponent(SpamLabel).props('marked')).toBe(true);
  });
});
