import { z } from 'zod';

export const GoogleCalendarStatusSchema = z.object({
  authenticated: z.boolean(),
  userEmail: z.string().nullish(),
});

export type GoogleCalendarStatus = z.infer<typeof GoogleCalendarStatusSchema>;

export const GoogleCalendarAuthResultSchema = z.object({
  success: z.boolean(),
  message: z.string(),
  userEmail: z.string().nullish(),
});

export type GoogleCalendarAuthResult = z.infer<typeof GoogleCalendarAuthResultSchema>;

const GoogleCalendarLegacyCandidateSchema = z.object({
  googleEventId: z.string(),
  etag: z.string().nullish(),
  summary: z.string(),
  description: z.string(),
  start: z.string(),
  location: z.string().nullish(),
});

const GoogleCalendarUnresolvedLegacyEventSchema = z.object({
  entryName: z.string(),
  entryDescription: z.string().default(''),
  syncId: z.string(),
  start: z.string(),
  candidates: z.array(GoogleCalendarLegacyCandidateSchema),
});

export type GoogleCalendarUnresolvedLegacyEvent = z.infer<typeof GoogleCalendarUnresolvedLegacyEventSchema>;

export const GoogleCalendarSyncResultSchema = z.object({
  calendarId: z.string(),
  eventsProcessed: z.number(),
  eventsCreated: z.number(),
  eventsUpdated: z.number(),
  errors: z.array(z.string()).optional(),
  unresolvedLegacyEvents: z.array(GoogleCalendarUnresolvedLegacyEventSchema).optional(),
});

export type GoogleCalendarSyncResult = z.infer<typeof GoogleCalendarSyncResultSchema>;

export interface GoogleCalendarAdoptedLegacyEvent {
  googleEventId: string;
  etag: string;
}

export interface GoogleCalendarSyncOptions {
  calendarId?: string;
  adoptedEvents?: Record<string, GoogleCalendarAdoptedLegacyEvent>;
  dismissedSyncIds?: string[];
}

export const GoogleCalendarDisconnectResultSchema = z.object({
  success: z.boolean(),
});

export type GoogleCalendarDisconnectResult = z.infer<typeof GoogleCalendarDisconnectResultSchema>;
