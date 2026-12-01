import type { AssetSpamMark } from '@/modules/assets/spam/use-asset-spam-estimate';
import { bigNumberify } from '@rotki/common';
import { createCustomPinia } from '@test/utils/create-pinia';
import { libraryDefaults } from '@test/utils/provide-defaults';
import { mount, type VueWrapper } from '@vue/test-utils';
import { setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import DashboardAssetWarnings from '@/modules/dashboard/DashboardAssetWarnings.vue';

const token = 'eip155:1/erc20:0x0000000000000000000000000000000000000001';

/** Asset info never loads here, so the real component would stay on its skeleton. */
const AssetDetailsStub = {
  props: { asset: { default: '', type: String }, display: { default: undefined, type: Object } },
  template: '<div data-testid="asset-details" :data-ring="display?.ring"><slot name="title-suffix" /></div>',
};

const likelySpam: AssetSpamMark = {
  assessment: { prediction: { flagged: true, modelReasons: [], observedSignals: [], spamProbability: 0.97, threshold: 0.5 }, status: 'ready' },
  marked: false,
  ring: 'warning',
};

describe('dashboard-asset-warnings', () => {
  let wrapper: VueWrapper<InstanceType<typeof DashboardAssetWarnings>>;

  beforeEach(() => {
    const pinia = createCustomPinia();
    setActivePinia(pinia);
    wrapper = mount(DashboardAssetWarnings, {
      global: { plugins: [pinia], provide: libraryDefaults, stubs: { AssetDetails: AssetDetailsStub } },
      props: {
        asset: { amount: bigNumberify(1), asset: token, price: bigNumberify(1), value: bigNumberify(1) },
        isAssetMissing: false,
      },
    });
  });

  afterEach(() => {
    wrapper.unmount();
  });

  it('should show no ring or label without a spam mark', () => {
    expect(wrapper.get('[data-testid="asset-details"]').attributes('data-ring')).toBeUndefined();
    expect(wrapper.find('[data-testid="spam-state"]').exists()).toBe(false);
  });

  it.each<[string, AssetSpamMark, string, string]>([
    ['flagged by the model', likelySpam, 'warning', 'spam_estimate.likely_spam'],
    ['already marked', { marked: true, ring: 'error' }, 'error', 'spam_estimate.marked'],
  ])('should ring and label a token %s', async (_, spam, ring, label) => {
    await wrapper.setProps({ spam });

    expect(wrapper.get('[data-testid="asset-details"]').attributes('data-ring')).toBe(ring);
    expect(wrapper.find('[data-testid="spam-state"]').text()).toBe(label);
  });
});
