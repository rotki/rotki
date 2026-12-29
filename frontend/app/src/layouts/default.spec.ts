import { shallowMount } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import DefaultLayout from './default.vue';

vi.mock('@/modules/shell/app/AppHost.vue', () => ({ default: { name: 'AppHost' } }));
vi.mock('@/modules/shell/app/AppCore.vue', () => ({ default: { name: 'AppCore' } }));

vi.mock('@/modules/auth/use-session-load', () => ({
  useDataLoader: (): object => ({ load: vi.fn() }),
}));

describe('authenticated layout', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each([true, false])('should acknowledge only a replacement renderer on mount (recovering=%s)', (recovering) => {
    const rendererRecovered = vi.fn<() => void>();
    vi.stubGlobal('interop', { isRecovering: () => recovering, rendererRecovered });
    shallowMount(DefaultLayout);
    expect(rendererRecovered).toHaveBeenCalledTimes(recovering ? 1 : 0);
  });
});
