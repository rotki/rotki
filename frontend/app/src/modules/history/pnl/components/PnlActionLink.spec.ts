import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import PnlActionLink from '@/modules/history/pnl/components/PnlActionLink.vue';

function mountLink(props: Partial<InstanceType<typeof PnlActionLink>['$props']> = {}, attrs: Record<string, string> = {}): VueWrapper {
  return mount(PnlActionLink, {
    attrs,
    global: {
      stubs: {
        RouterLink: RouterLinkStub,
        RuiIcon: RuiIconStub,
      },
    },
    props: {
      to: { name: '/settings/accounting/' },
      ...props,
    },
    slots: {
      default: 'Review issues',
    },
  });
}

describe('pnlActionLink', () => {
  it('should render an active RouterLink with the accessible link color, focus ring, route, and size', () => {
    const xsWrapper = mountLink({}, { 'data-testid': 'test-link' });
    const link = xsWrapper.getComponent(RouterLinkStub);
    expect(link.props('to')).toEqual({ name: '/settings/accounting/' });
    expect(link.attributes('data-testid')).toBe('test-link');
    expect(link.classes()).toContain('text-xs');
    expect(link.classes()).toContain('text-rui-link');
    expect(link.classes()).toContain('hover:underline');
    expect(link.classes()).toContain('focus-visible:focus-ring');
    expect(link.classes()).not.toContain('text-rui-primary');
    expect(link.classes()).not.toContain('outline-0');
    expect(link.classes()).not.toContain('outline-hidden');
    expect(link.text()).toContain('Review issues');

    const smWrapper = mountLink({ size: 'sm' });
    expect(smWrapper.getComponent(RouterLinkStub).classes()).toContain('text-sm');
  });

  it('should render a non-focusable disabled link span when disabled', () => {
    const wrapper = mountLink({ disabled: true }, { 'data-testid': 'disabled-link' });

    expect(wrapper.findComponent(RouterLinkStub).exists()).toBe(false);
    const el = wrapper.get('[data-testid="disabled-link"]');
    expect(el.element.tagName).toBe('SPAN');
    expect(el.attributes('role')).toBe('link');
    expect(el.attributes('aria-disabled')).toBe('true');
    expect(el.attributes('href')).toBeUndefined();
    expect(el.attributes('tabindex')).toBeUndefined();
    expect(el.classes()).toContain('text-rui-link');
    expect(el.classes()).not.toContain('text-rui-primary');
    expect(el.text()).toContain('Review issues');
  });
});
