import type { SpamAssessment } from './use-spam-assessments';
import { mockT } from '@test/i18n';
import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import SpamLabel from './SpamLabel.vue';

/** Renders the popover only while open, as the real menu does, so tests open it through the label. */
const RuiMenu = {
  emits: ['update:modelValue'],
  props: ['modelValue', 'menuLabel'],
  template: `<div>
    <slot name="activator" :attrs="{ onClick: () => $emit('update:modelValue', true) }" />
    <div v-if="modelValue"><slot /></div>
  </div>`,
};

function ready(flagged: boolean): SpamAssessment {
  return { prediction: { flagged, modelReasons: [], observedSignals: [], spamProbability: flagged ? 0.97 : 0.06, threshold: 0.5 }, status: 'ready' };
}

function mountLabel(props: { assessment?: SpamAssessment; marked?: boolean }, actions?: string): VueWrapper<InstanceType<typeof SpamLabel>> {
  return mount(SpamLabel, {
    global: {
      stubs: {
        RuiMenu,
        SpamAssessmentDetails: { props: ['assessment'], template: '<div data-testid="details" />' },
      },
    },
    props,
    slots: actions ? { actions } : {},
  });
}

describe('spamLabel', () => {
  it('should label a flagged estimate as likely spam and show the details on click', async () => {
    const wrapper = mountLabel({ assessment: ready(true) }, '<button data-testid="action" />');

    const label = wrapper.get('[data-testid=spam-state]');
    expect(label.text()).toBe(mockT('spam_estimate.likely_spam'));
    expect(label.element.tagName).toBe('BUTTON');
    expect(wrapper.find('[data-testid=spam-popover]').exists()).toBe(false);

    await label.trigger('click');

    expect(wrapper.find('[data-testid=details]').exists()).toBe(true);
    expect(wrapper.find('[data-testid=action]').exists()).toBe(true);
  });

  it('should label a marked token as spam and explain the decision instead of an estimate', async () => {
    const wrapper = mountLabel({ marked: true });

    const label = wrapper.get('[data-testid=spam-state]');
    expect(label.text()).toBe(mockT('spam_estimate.marked'));

    await label.trigger('click');

    expect(wrapper.get('[data-testid=spam-popover]').text()).toContain(mockT('spam_estimate.marked_hint'));
    expect(wrapper.find('[data-testid=details]').exists()).toBe(false);
  });

  it.each<[string, SpamAssessment | undefined]>([
    ['an unflagged estimate', ready(false)],
    ['a loading estimate', { status: 'loading' }],
    ['no estimate', undefined],
  ])('should render nothing for %s', (_, assessment) => {
    expect(mountLabel({ assessment }).find('[data-testid=spam-state]').exists()).toBe(false);
  });

  it('should not let a click reach the asset row behind it', async () => {
    const wrapper = mount({
      components: { SpamLabel },
      data: () => ({ assessment: ready(true), rowClicks: 0 }),
      template: '<div @click="rowClicks++"><SpamLabel :assessment="assessment" /></div>',
    }, { global: { stubs: { RuiMenu, SpamAssessmentDetails: true } } });

    await wrapper.get('[data-testid=spam-state]').trigger('click');

    expect(wrapper.vm.rowClicks).toBe(0);
  });
});
