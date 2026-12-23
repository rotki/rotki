import type { ReleaseSponsor } from '@/modules/premium/release-sponsor';
import type { useInterop } from '@/modules/shell/app/use-electron-interop';
import { externalLinks } from '@shared/external-links';
import { createMock } from '@test/utils/create-mock';
import { mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { createPinia, setActivePinia, storeToRefs } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useMainStore } from '@/modules/core/common/use-main-store';
import SponsorshipView from '@/modules/premium/SponsorshipView.vue';

const SPONSOR: ReleaseSponsor = { image: '/assets/images/sponsorship/acme.png', name: 'Acme Wallet' };

const release = vi.hoisted((): { sponsor: ReleaseSponsor | undefined } => ({ sponsor: undefined }));

vi.mock('@/modules/premium/release-sponsor', (): Record<string, unknown> => ({
  get RELEASE_SPONSOR(): ReleaseSponsor | undefined {
    return release.sponsor;
  },
}));

vi.mock('@/modules/shell/app/use-electron-interop', (): Record<string, unknown> => ({
  useInterop: (): ReturnType<typeof useInterop> => createMock<ReturnType<typeof useInterop>>({
    isPackaged: false,
    openUrl: vi.fn(),
  }),
}));

describe('sponsorship-view', () => {
  beforeEach((): void => {
    setActivePinia(createPinia());
    vi.stubEnv('VITE_DEMO_MODE', undefined);
    release.sponsor = undefined;

    const { version } = storeToRefs(useMainStore());
    set(version, { downloadUrl: '', latestVersion: '', version: '1.45.0' });
  });

  afterEach((): void => {
    vi.unstubAllEnvs();
  });

  function createWrapper(drawer: boolean): VueWrapper<InstanceType<typeof SponsorshipView>> {
    return mount(SponsorshipView, { props: { drawer } });
  }

  describe.each([
    { drawer: false, place: 'login screen' },
    { drawer: true, place: 'drawer' },
  ])('on the $place', ({ drawer }) => {
    it('should show the sponsor of the release with a link to sponsor the next one', () => {
      release.sponsor = SPONSOR;
      const wrapper = createWrapper(drawer);

      expect(wrapper.find('[data-testid=sponsorship-name]').text()).toBe(SPONSOR.name);
      expect(wrapper.find(`img[alt="${SPONSOR.name}"]`).attributes('src')).toBe(SPONSOR.image);
      expect(wrapper.find('a').attributes('href')).toBe(externalLinks.sponsor);
      expect(wrapper.find('[data-testid=sponsorship-placeholder]').exists()).toBe(false);
      expect(wrapper.find('[data-testid=sponsorship-version]').text()).toContain('1.45.0');
    });

    it('should advertise the free slot when the release has no sponsor', () => {
      const wrapper = createWrapper(drawer);

      const placeholder = wrapper.find('[data-testid=sponsorship-placeholder]');
      expect(placeholder.text()).toContain('sponsorship.placeholder');
      expect(placeholder.find('a').attributes('href')).toBe(externalLinks.sponsorPlaceholder);
      expect(wrapper.find('[data-testid=sponsorship-name]').exists()).toBe(false);
      expect(wrapper.find('[data-testid=sponsorship-version]').text()).toContain('1.45.0');
    });

    it.each([
      { sponsor: SPONSOR, state: 'a sponsor' },
      { sponsor: undefined, state: 'no sponsor' },
    ])('should show only the version in demo mode with $state', ({ sponsor }) => {
      release.sponsor = sponsor;
      vi.stubEnv('VITE_DEMO_MODE', 'patch');
      const wrapper = createWrapper(drawer);

      expect(wrapper.find('[data-testid=sponsorship-version]').text()).toContain('1.45.0');
      expect(wrapper.findAll('img, svg, a')).toHaveLength(0);
    });
  });
});
