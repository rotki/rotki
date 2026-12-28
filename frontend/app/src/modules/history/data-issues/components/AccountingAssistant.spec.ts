import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { createPinia, setActivePinia, storeToRefs } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { usePremiumStore } from '@/modules/premium/use-premium-store';
import { PremiumFeature } from '@/modules/session/types';
import { createRuiPlugin } from '@/plugins/rui';
import AccountingAssistant from './AccountingAssistant.vue';

const copy = vi.fn<Clipboard['writeText']>();
const toggle = '[data-testid="accounting-assistant-toggle"]';
const copyButton = '[data-testid="accounting-assistant-copy"]';
const preview = '[data-testid="accounting-assistant-preview"]';

describe('accountingAssistant', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    const { capabilities, premium } = storeToRefs(usePremiumStore());
    set(premium, true);
    set(capabilities, { currentTier: 'Basic', [PremiumFeature.MCP]: { enabled: true, minimumTier: 'Basic' } });
    copy.mockReset();
    vi.spyOn(navigator.clipboard, 'writeText').mockImplementation(copy);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  async function open(context: InstanceType<typeof AccountingAssistant>['$props']['context']): Promise<VueWrapper<InstanceType<typeof AccountingAssistant>>> {
    const wrapper = mount(AccountingAssistant, {
      global: { plugins: [createRuiPlugin({})], stubs: { InternalLink: { template: '<a><slot /></a>' } } },
      props: { context },
    });
    await wrapper.get(toggle).trigger('click');
    return wrapper;
  }

  it('should preserve asset and location and prevent copying a prompt for an unsupported report scope', async () => {
    const wrapper = await open({ filter: { asset: 'ETH', location: 'ethereum' }, report: 'drivers' });
    expect(wrapper.get(preview).text()).toContain('{"asset":"ETH","location":"ethereum"}');
    await wrapper.setProps({ context: { filter: { locationLabels: ['private account'] }, report: 'readiness' } });
    expect(wrapper.text()).toContain('ai_assistant.pnl_filters_unsupported');
    expect(wrapper.find(preview).exists()).toBe(false);
    expect(wrapper.find(copyButton).exists()).toBe(false);
  });

  it('should copy the loaded PnL period and update the prompt for open bounds and all time', async () => {
    const wrapper = await open({ filter: { fromTimestamp: 1735689600, toTimestamp: 1767225599 }, report: 'readiness' });
    await wrapper.get(copyButton).trigger('click');
    expect(copy).toHaveBeenCalledWith('ai_assistant.boundary ai_assistant.pnl_readiness_prompt::{"from_timestamp":1735689600,"to_timestamp":1767225599}');
    await wrapper.setProps({ context: { filter: { toTimestamp: 123 }, report: 'drivers' } });
    expect(wrapper.get(preview).text()).toBe('ai_assistant.boundary ai_assistant.pnl_drivers_prompt::{"to_timestamp":123}');
    await wrapper.setProps({ context: { filter: {}, report: 'drivers' } });
    expect(wrapper.get(preview).text()).toBe('ai_assistant.boundary ai_assistant.pnl_drivers_prompt::{}');
  });

  it('should describe the investigation before revealing the prompt', async () => {
    const wrapper = await open({ id: 482, kind: 'missing_cost_basis' });
    await wrapper.get(toggle).trigger('click');
    expect(wrapper.get(toggle).text()).toContain('ai_assistant.acquisition_title');
    expect(wrapper.get(toggle).text()).toContain('ai_assistant.acquisition_hint');
    expect(wrapper.find(preview).exists()).toBe(false);
    await wrapper.setProps({ context: 'triage' });
    expect(wrapper.get(toggle).text()).toContain('ai_assistant.triage_hint');
  });

  it('should copy the preview for the current issue and never interpolate arbitrary kind text', async () => {
    const wrapper = await open({ id: 482, kind: 'negative_balance' });
    expect(wrapper.get(preview).text()).toBe('ai_assistant.boundary ai_assistant.issue_prompt::482 ai_assistant.balance ai_assistant.next_steps');
    await wrapper.get(copyButton).trigger('click');
    expect(copy).toHaveBeenCalledWith(wrapper.get(preview).text());
    await flushPromises();
    expect(wrapper.text()).toContain('ai_assistant.copied');
    await wrapper.setProps({ context: { id: 123, kind: 'untrusted text' } });
    expect(wrapper.text()).not.toContain('ai_assistant.copied');
    expect(wrapper.get(preview).text()).toBe('ai_assistant.boundary ai_assistant.issue_prompt::123 ai_assistant.transaction ai_assistant.next_steps');
  });

  it('should keep the triage prompt available for manual copying when clipboard access fails', async () => {
    copy.mockRejectedValueOnce(new Error('denied'));
    const wrapper = await open('triage');
    await wrapper.get(copyButton).trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('ai_assistant.copy_failed');
    expect(wrapper.get(preview).text()).toBe('ai_assistant.boundary ai_assistant.triage_prompt');
  });

  it('should explain the plan requirement and show setup when access is unavailable', async () => {
    set(storeToRefs(usePremiumStore()).premium, false);
    const wrapper = await open('triage');
    expect(wrapper.text()).toContain('ai_assistant.premium');
    expect(wrapper.text()).toContain('ai_assistant.setup');
    expect(wrapper.find(copyButton).exists()).toBe(false);
  });
});
