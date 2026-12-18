import type { GoogleCalendarUnresolvedLegacyEvent } from '@/modules/settings/types/google-calendar';
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import GoogleCalendarLegacyMatches from '@/modules/calendar/GoogleCalendarLegacyMatches.vue';

const sampleEvents: GoogleCalendarUnresolvedLegacyEvent[] = [
  {
    candidates: [
      {
        description: 'Renew domain',
        etag: '"etag-1"',
        googleEventId: 'legacy_1',
        isShared: false,
        location: 'Office',
        end: '2026-04-15T15:00:00+00:00',
        start: '2026-04-15T12:00:00+00:00',
        summary: 'ENS Renewal',
      },
    ],
    entryDescription: 'Local wallet description',
    entryName: 'ENS Renewal',
    entryRevision: 'rev-1',
    end: '2026-04-15T13:00:00+00:00',
    start: '2026-04-15T12:00:00+00:00',
    syncId: 'sync_1',
  },
];

describe('googleCalendarLegacyMatches', () => {
  it('should render candidate details and emit adopt and dismiss payloads', async () => {
    const wrapper = mount(GoogleCalendarLegacyMatches, {
      props: {
        events: sampleEvents,
        isSyncing: false,
      },
    });

    expect(wrapper.text()).toContain('ENS Renewal');
    expect(wrapper.text()).toContain('external_services.google_calendar.legacy_local_notes');
    expect(wrapper.text()).toContain('external_services.google_calendar.legacy_google_notes');
    expect(wrapper.text()).toContain('Local wallet description');
    expect(wrapper.text()).toContain('Renew domain');
    expect(wrapper.text()).toContain('Office');
    expect(wrapper.get('[data-testid=google-calendar-legacy-local-end]').text()).toContain('2026-04-15T13:00:00+00:00');
    expect(wrapper.get('[data-testid=google-calendar-legacy-candidate-end]').text()).toContain('2026-04-15T15:00:00+00:00');

    await wrapper.find('[data-testid=google-calendar-adopt-legacy]').trigger('click');
    await wrapper.find('[data-testid=google-calendar-dismiss-legacy]').trigger('click');

    expect(wrapper.emitted('adopt')).toEqual([[{ entryRevision: 'rev-1', etag: '"etag-1"', googleEventId: 'legacy_1', syncId: 'sync_1' }]]);
    expect(wrapper.emitted('dismiss')).toEqual([[{ entryRevision: 'rev-1', syncId: 'sync_1' }]]);
  });

  it('should explain why a shared event cannot be linked and allow creating a separate event', async () => {
    const wrapper = mount(GoogleCalendarLegacyMatches, {
      props: {
        events: sampleEvents.map(event => ({
          ...event,
          candidates: event.candidates.map(candidate => ({ ...candidate, isShared: true })),
        })),
        isSyncing: false,
      },
    });

    expect(wrapper.text()).toContain('external_services.google_calendar.legacy_shared');
    const link = wrapper.get('[data-testid=google-calendar-adopt-legacy]');
    expect(link.attributes('disabled')).toBeDefined();
    await link.trigger('click');
    expect(wrapper.emitted('adopt')).toBeUndefined();
    await wrapper.get('[data-testid=google-calendar-dismiss-legacy]').trigger('click');
    expect(wrapper.emitted('dismiss')).toEqual([[{ entryRevision: 'rev-1', syncId: 'sync_1' }]]);
  });

  it('should disable action buttons while a sync is in progress', () => {
    const wrapper = mount(GoogleCalendarLegacyMatches, {
      props: {
        events: sampleEvents,
        isSyncing: true,
      },
    });

    expect(wrapper.find('[data-testid=google-calendar-adopt-legacy]').attributes('disabled')).toBeDefined();
    expect(wrapper.find('[data-testid=google-calendar-dismiss-legacy]').attributes('disabled')).toBeDefined();
  });

  it('should render a fallback label when a candidate has neither description nor location', () => {
    const wrapper = mount(GoogleCalendarLegacyMatches, {
      props: {
        events: [{
          candidates: [{
            description: '',
            googleEventId: 'legacy_blank',
            isShared: false,
            location: null,
            end: '2026-04-15T13:00:00+00:00',
            start: '2026-04-15T12:00:00+00:00',
            summary: 'Standup',
          }],
          entryDescription: '',
          entryName: 'Standup',
          entryRevision: 'rev-1',
          end: '2026-04-15T13:00:00+00:00',
          start: '2026-04-15T12:00:00+00:00',
          syncId: 'sync_blank',
        }],
        isSyncing: false,
      },
    });

    expect(wrapper.find('[data-testid=google-calendar-legacy-local-description]').text())
      .toContain('external_services.google_calendar.legacy_no_local_description');
    expect(wrapper.find('[data-testid=google-calendar-legacy-candidate]').text())
      .toContain('external_services.google_calendar.legacy_no_description');
  });

  it('should disable adopt when a candidate lacks an etag', async () => {
    const wrapper = mount(GoogleCalendarLegacyMatches, {
      props: {
        events: [{
          candidates: [{
            description: 'No version tag',
            etag: null,
            googleEventId: 'legacy_no_etag',
            isShared: false,
            location: null,
            end: '2026-04-15T13:00:00+00:00',
            start: '2026-04-15T12:00:00+00:00',
            summary: 'Standup',
          }],
          entryDescription: '',
          entryName: 'Standup',
          entryRevision: 'rev-1',
          end: '2026-04-15T13:00:00+00:00',
          start: '2026-04-15T12:00:00+00:00',
          syncId: 'sync_no_etag',
        }],
        isSyncing: false,
      },
    });

    const adoptButton = wrapper.find('[data-testid=google-calendar-adopt-legacy]');
    expect(adoptButton.attributes('disabled')).toBeDefined();
    await adoptButton.trigger('click');
    expect(wrapper.emitted('adopt')).toBeUndefined();
  });
});
