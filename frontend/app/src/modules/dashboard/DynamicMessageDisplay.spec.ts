import type { DashboardMessage } from '@/modules/core/messaging/dynamic-messages';
import { mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, describe, expect, it } from 'vitest';
import DynamicMessageDisplay from '@/modules/dashboard/DynamicMessageDisplay.vue';

describe('dynamicMessageDisplay', () => {
  let wrapper: VueWrapper<InstanceType<typeof DynamicMessageDisplay>>;

  const messages: DashboardMessage[] = [{ message: 'A new version is out', period: { end: 2, start: 1 } }];

  afterEach(() => {
    wrapper?.unmount();
  });

  it('should name the icon-only dismiss button and emit on click', async () => {
    wrapper = mount(DynamicMessageDisplay, { props: { messages } });

    const dismiss = wrapper.find('button[aria-label]');
    expect(dismiss.attributes('aria-label')).toBe('common.actions.dismiss');

    await dismiss.trigger('click');

    expect(wrapper.emitted('dismiss')).toHaveLength(1);
  });
});
