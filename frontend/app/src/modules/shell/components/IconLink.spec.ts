import type { useInterop } from '@/modules/shell/app/use-electron-interop';
import { createMock } from '@test/utils/create-mock';
import { mount } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import IconLink from '@/modules/shell/components/IconLink.vue';

vi.mock('@/modules/shell/app/use-electron-interop', (): Record<string, unknown> => ({
  useInterop: (): ReturnType<typeof useInterop> => createMock<ReturnType<typeof useInterop>>({
    isPackaged: false,
    openUrl: vi.fn(),
  }),
}));

describe('modules/shell/components/IconLink', () => {
  it('should name a link that shows only its icon', () => {
    const wrapper = mount(IconLink, { props: { url: 'https://etherscan.io/nft/0x1/1' } });

    expect(wrapper.find('a').attributes('aria-label')).toBe('hash_link.open_link');
  });

  it('should leave a link with text to be named by it', () => {
    const wrapper = mount(IconLink, { props: { text: 'Etherscan', url: 'https://etherscan.io/nft/0x1/1' } });

    expect(wrapper.find('a').attributes('aria-label')).toBeUndefined();
    expect(wrapper.find('a').text()).toContain('Etherscan');
  });
});
