import type { GoogleCalendarUnresolvedLegacyEvent } from '@/modules/settings/types/google-calendar';
import { mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, ref } from 'vue';
import GoogleCalendarIntegration from '@/modules/calendar/GoogleCalendarIntegration.vue';

const { interop } = vi.hoisted(() => ({ interop: { isPackaged: false, openUrl: vi.fn() } }));

vi.mock('@/modules/shell/app/use-electron-interop', () => ({
  useInterop: (): typeof interop => interop,
}));

const registerOAuthCallbackHandler = vi.fn();
const unregisterOAuthCallbackHandler = vi.fn();

vi.mock('@/modules/shell/app/use-backend-messages', () => ({
  useBackendMessages: (): {
    registerOAuthCallbackHandler: typeof registerOAuthCallbackHandler;
    unregisterOAuthCallbackHandler: typeof unregisterOAuthCallbackHandler;
  } => ({ registerOAuthCallbackHandler, unregisterOAuthCallbackHandler }),
}));

const handleOAuthCallback = vi.fn();

const calendarApi = {
  adoptLegacyEvent: vi.fn(async () => Promise.resolve()),
  cancelAuthorization: vi.fn(),
  cancelTokenInput: vi.fn(),
  checkStatus: vi.fn(async () => Promise.resolve()),
  connect: vi.fn(async () => Promise.resolve()),
  connectedUserEmail: ref<string>(''),
  disconnect: vi.fn(async () => Promise.resolve()),
  dismissLegacyEvent: vi.fn(async () => Promise.resolve()),
  failure: ref<string>(),
  handleOAuthCallback,
  isAuthorizing: ref<boolean>(false),
  isConnected: ref<boolean>(false),
  isSyncing: ref<boolean>(false),
  modelManualRefreshToken: ref<string>(''),
  modelManualToken: ref<string>(''),
  showTokenInput: ref<boolean>(false),
  submitManualToken: vi.fn(async () => Promise.resolve()),
  sync: vi.fn(async () => Promise.resolve()),
  unresolvedLegacyEvents: ref<GoogleCalendarUnresolvedLegacyEvent[]>([]),
};

vi.mock('@/modules/calendar/use-google-calendar-integration', () => ({
  useGoogleCalendarIntegration: (): typeof calendarApi => calendarApi,
}));

describe('googleCalendarIntegration', () => {
  let wrapper: VueWrapper<InstanceType<typeof GoogleCalendarIntegration>>;

  beforeEach(() => {
    vi.clearAllMocks();
    interop.isPackaged = false;
    set(calendarApi.isConnected, false);
    set(calendarApi.isAuthorizing, false);
    set(calendarApi.isSyncing, false);
    set(calendarApi.showTokenInput, false);
    set(calendarApi.connectedUserEmail, '');
    set(calendarApi.modelManualToken, '');
    set(calendarApi.modelManualRefreshToken, '');
    set(calendarApi.failure, undefined);
    set(calendarApi.unresolvedLegacyEvents, []);
    wrapper = mount(GoogleCalendarIntegration);
  });

  afterEach(() => {
    wrapper.unmount();
  });

  it('should read the status and listen for the callback while it is mounted', () => {
    expect(calendarApi.checkStatus).toHaveBeenCalledOnce();
    expect(registerOAuthCallbackHandler).toHaveBeenCalledWith(handleOAuthCallback);
    expect(unregisterOAuthCallbackHandler).not.toHaveBeenCalled();

    wrapper.unmount();

    // The same handler has to come back off, or the next mount stacks another one on top.
    expect(unregisterOAuthCallbackHandler).toHaveBeenCalledWith(handleOAuthCallback);
  });

  it('should offer to connect while disconnected', async () => {
    expect(wrapper.find('[data-testid=google-calendar-sync]').exists()).toBe(false);

    await wrapper.find('[data-testid=google-calendar-connect]').trigger('click');

    expect(calendarApi.connect).toHaveBeenCalledOnce();
  });

  it('should offer to cancel only while authorizing', async () => {
    expect(wrapper.find('[data-testid=google-calendar-cancel-authorization]').exists()).toBe(false);

    set(calendarApi.isAuthorizing, true);
    await nextTick();

    expect(wrapper.find('[data-testid=google-calendar-connect]').attributes('disabled')).toBeDefined();
    await wrapper.find('[data-testid=google-calendar-cancel-authorization]').trigger('click');

    expect(calendarApi.cancelAuthorization).toHaveBeenCalledOnce();
  });

  describe('the manual token form', () => {
    beforeEach(async () => {
      set(calendarApi.showTokenInput, true);
      await nextTick();
    });

    it('should stay hidden in the packaged app, which gets the tokens back over ipc', async () => {
      wrapper.unmount();
      interop.isPackaged = true;
      wrapper = mount(GoogleCalendarIntegration);
      await nextTick();

      expect(wrapper.find('[data-testid=google-calendar-access-token]').exists()).toBe(false);
    });

    it('should refuse to submit until both tokens are filled in', async () => {
      expect(wrapper.find('[data-testid=google-calendar-submit-token]').attributes('disabled')).toBeDefined();

      set(calendarApi.modelManualToken, 'access');
      await nextTick();
      expect(wrapper.find('[data-testid=google-calendar-submit-token]').attributes('disabled')).toBeDefined();

      set(calendarApi.modelManualRefreshToken, 'refresh');
      await nextTick();
      expect(wrapper.find('[data-testid=google-calendar-submit-token]').attributes('disabled')).toBeUndefined();

      await wrapper.find('[data-testid=google-calendar-submit-token]').trigger('click');
      expect(calendarApi.submitManualToken).toHaveBeenCalledOnce();
    });

    it('should name a rejected token on the token field rather than in the card', async () => {
      set(calendarApi.failure, 'token rejected');
      await nextTick();

      expect(wrapper.find('[data-testid=google-calendar-access-token]').text()).toContain('token rejected');
      expect(wrapper.find('[data-testid=google-calendar-error]').exists()).toBe(false);
    });

    it('should hand the cancel back to the composable', async () => {
      await wrapper.find('[data-testid=google-calendar-cancel-token]').trigger('click');

      expect(calendarApi.cancelTokenInput).toHaveBeenCalledOnce();
    });
  });

  describe('once connected', () => {
    beforeEach(async () => {
      set(calendarApi.isConnected, true);
      await nextTick();
    });

    it('should name the connected account when the backend reported one', async () => {
      expect(wrapper.find('[data-testid=google-calendar-status]').text())
        .toBe('external_services.google_calendar.connected_status');

      set(calendarApi.connectedUserEmail, 'someone@example.com');
      await nextTick();

      expect(wrapper.find('[data-testid=google-calendar-status]').text()).toContain('someone@example.com');
    });

    it('should sync and disconnect through the composable', async () => {
      await wrapper.find('[data-testid=google-calendar-sync]').trigger('click');
      await wrapper.find('[data-testid=google-calendar-disconnect]').trigger('click');

      expect(calendarApi.sync).toHaveBeenCalledOnce();
      expect(calendarApi.disconnect).toHaveBeenCalledOnce();
      expect(wrapper.find('[data-testid=google-calendar-connect]').exists()).toBe(false);
    });

    it('should hold the sync button while a sync is running', async () => {
      set(calendarApi.isSyncing, true);
      await nextTick();

      expect(wrapper.find('[data-testid=google-calendar-sync]').attributes('disabled')).toBeDefined();
    });

    it('should render pending legacy matches and forward adopt and dismiss actions', async () => {
      set(calendarApi.unresolvedLegacyEvents, [{
        candidates: [{
          description: 'Old synced notes',
          etag: '"etag-g-1"',
          googleEventId: 'legacy_g_1',
          isShared: false,
          location: 'Room A',
          end: '2026-04-15T13:00:00+00:00',
          start: '2026-04-15T12:00:00+00:00',
          summary: 'ENS Renewal',
        }],
        entryDescription: 'Updated local notes',
        entryName: 'ENS Renewal',
        entryRevision: 'rev-1',
        end: '2026-04-15T13:00:00+00:00',
        start: '2026-04-15T12:00:00+00:00',
        syncId: 'sync_1',
      }]);
      await nextTick();

      expect(wrapper.find('[data-testid=google-calendar-legacy-matches]').exists()).toBe(true);
      await wrapper.find('[data-testid=google-calendar-adopt-legacy]').trigger('click');
      await wrapper.find('[data-testid=google-calendar-dismiss-legacy]').trigger('click');

      expect(calendarApi.adoptLegacyEvent).toHaveBeenCalledWith({
        entryRevision: 'rev-1',
        etag: '"etag-g-1"',
        googleEventId: 'legacy_g_1',
        syncId: 'sync_1',
      });
      expect(calendarApi.dismissLegacyEvent).toHaveBeenCalledWith({ entryRevision: 'rev-1', syncId: 'sync_1' });
    });
  });

  it('should name a failure in the card while the token form is closed', async () => {
    set(calendarApi.failure, 'sync broke');
    await nextTick();

    const strip = wrapper.find('[data-testid=google-calendar-error]');
    expect(strip.text()).toContain('sync broke');
    expect(strip.find('[data-testid=failure-strip-retry]').exists()).toBe(false);
  });
});
