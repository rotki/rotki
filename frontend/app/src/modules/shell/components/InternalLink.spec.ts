import { flushPromises, mount } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import { createMemoryHistory, createRouter, type Router } from 'vue-router';
import InternalLink from './InternalLink.vue';

vi.mock('vue-router', async () => vi.importActual<typeof import('vue-router')>('vue-router'));

async function setupRouter(): Promise<Router> {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { component: {}, path: '/' },
      { component: {}, path: '/dashboard/' },
    ],
  });
  await router.push('/');
  return router;
}

describe('internal link', () => {
  it('should render a single interactive link and navigate once through the router', async () => {
    const router = await setupRouter();
    const wrapper = mount(InternalLink, {
      attrs: { 'aria-label': 'Go home' },
      global: { plugins: [router], stubs: { RouterLink: false } },
      props: { activeClass: 'selected', exactActiveClass: 'current', to: '/dashboard/' },
      slots: { default: 'Home' },
    });

    const link = wrapper.get('a');
    expect(link.attributes('href')).toBe('/dashboard/');
    expect(link.attributes('aria-label')).toBe('Go home');
    expect(link.text()).toBe('Home');
    expect(link.find('button, a[href]').exists()).toBe(false);

    const push = vi.spyOn(router, 'push');
    await link.trigger('click');
    await flushPromises();
    expect(push).toHaveBeenCalledOnce();
    expect(link.classes()).toEqual(expect.arrayContaining(['selected', 'current']));
  });

  it('should support a leading icon and replace navigation while suppressing modified clicks', async () => {
    const router = await setupRouter();
    const wrapper = mount(InternalLink, {
      global: { plugins: [router], stubs: { RouterLink: false } },
      props: { replace: true, to: '/dashboard/', variant: 'default' },
      slots: { default: 'Home', prepend: '<span aria-hidden="true">←</span>' },
    });

    const link = wrapper.get('a');
    expect(link.text()).toContain('←');
    expect(link.find('button, a[href]').exists()).toBe(false);

    const replace = vi.spyOn(router, 'replace');
    for (const modifier of ['ctrlKey', 'metaKey', 'shiftKey']) {
      const event = new MouseEvent('click', { cancelable: true, [modifier]: true });
      link.element.dispatchEvent(event);
      expect(event.defaultPrevented).toBe(true);
    }
    expect(replace).not.toHaveBeenCalled();
    await link.trigger('click');
    expect(replace).toHaveBeenCalledOnce();
  });
});
