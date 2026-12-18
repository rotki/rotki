<script setup lang="ts">
import type {
  GoogleCalendarLegacyDismissal,
  GoogleCalendarLegacySelection,
  GoogleCalendarUnresolvedLegacyEvent,
} from '@/modules/settings/types/google-calendar';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';

const { events, isSyncing } = defineProps<{
  events: readonly GoogleCalendarUnresolvedLegacyEvent[];
  isSyncing: boolean;
}>();

const emit = defineEmits<{
  adopt: [payload: GoogleCalendarLegacySelection];
  dismiss: [payload: GoogleCalendarLegacyDismissal];
}>();

const { t } = useI18n({ useScope: 'global' });

function onAdopt(
  { entryRevision, syncId }: GoogleCalendarUnresolvedLegacyEvent,
  { etag, googleEventId, isShared }: GoogleCalendarUnresolvedLegacyEvent['candidates'][number],
): void {
  if (isShared || !etag)
    return;
  emit('adopt', { entryRevision, etag, googleEventId, syncId });
}
</script>

<template>
  <div
    class="flex flex-col gap-3 rounded-lg border border-rui-warning/40 bg-rui-warning/5 p-3"
    data-testid="google-calendar-legacy-matches"
  >
    <div class="flex items-start gap-2">
      <RuiIcon
        name="lu-triangle-alert"
        size="16"
        class="mt-0.5 shrink-0 text-rui-warning"
      />
      <div class="flex flex-col gap-1">
        <div class="text-sm font-medium text-rui-text">
          {{ t('external_services.google_calendar.legacy_matches_title') }}
        </div>
        <div class="text-xs leading-relaxed text-rui-text-secondary">
          {{ t('external_services.google_calendar.legacy_matches_description') }}
        </div>
      </div>
    </div>

    <div class="flex flex-col gap-2">
      <div
        v-for="event in events"
        :key="event.syncId"
        class="flex flex-col gap-2 rounded border border-rui-divider bg-rui-surface p-2.5"
        data-testid="google-calendar-legacy-match-item"
      >
        <div class="flex flex-wrap items-baseline justify-between gap-2">
          <span class="wrap-anywhere text-sm font-medium text-rui-text">{{ event.entryName }}</span>
          <span class="text-xs text-rui-text-secondary">{{ event.start }}</span>
        </div>

        <div
          class="text-xs text-rui-text-secondary"
          data-testid="google-calendar-legacy-local-end"
        >
          {{ t('external_services.google_calendar.legacy_local_end') }} {{ event.end }}
        </div>

        <div
          class="flex flex-col gap-0.5 text-xs text-rui-text-secondary"
          data-testid="google-calendar-legacy-local-description"
        >
          <span class="font-medium text-rui-text">{{ t('external_services.google_calendar.legacy_local_notes') }}</span>
          <span class="wrap-anywhere whitespace-pre-wrap">{{ event.entryDescription || t('external_services.google_calendar.legacy_no_local_description') }}</span>
        </div>

        <div
          v-for="candidate in event.candidates"
          :key="candidate.googleEventId"
          class="flex flex-wrap items-center justify-end gap-2 border-t border-rui-divider/60 pt-2"
          data-testid="google-calendar-legacy-candidate"
        >
          <div class="flex min-w-0 basis-full flex-col gap-0.5 text-xs text-rui-text-secondary">
            <span data-testid="google-calendar-legacy-candidate-end">
              {{ t('external_services.google_calendar.legacy_google_end') }} {{ candidate.end || t('external_services.google_calendar.legacy_end_unavailable') }}
            </span>
            <span class="font-medium text-rui-text">{{ t('external_services.google_calendar.legacy_google_notes') }}</span>
            <span
              v-if="candidate.description"
              class="wrap-anywhere whitespace-pre-wrap"
            >
              {{ candidate.description }}
            </span>
            <span
              v-if="candidate.location"
              class="wrap-anywhere whitespace-pre-wrap"
            >
              {{ t('external_services.google_calendar.legacy_location', { location: candidate.location }) }}
            </span>
            <span
              v-if="!candidate.description"
              class="italic"
            >
              {{ t('external_services.google_calendar.legacy_no_description') }}
            </span>
            <span
              v-if="candidate.isShared"
              class="mt-1 font-medium text-rui-text"
            >
              {{ t('external_services.google_calendar.legacy_shared') }}
            </span>
          </div>
          <RuiButton
            color="primary"
            size="sm"
            variant="outlined"
            data-testid="google-calendar-adopt-legacy"
            :disabled="isSyncing || candidate.isShared || !candidate.etag"
            @click="onAdopt(event, candidate)"
          >
            {{ t('external_services.google_calendar.legacy_adopt') }}
          </RuiButton>
        </div>

        <div class="flex justify-end border-t border-rui-divider/60 pt-2">
          <RuiButton
            size="sm"
            variant="outlined"
            data-testid="google-calendar-dismiss-legacy"
            :disabled="isSyncing"
            @click="emit('dismiss', { entryRevision: event.entryRevision, syncId: event.syncId })"
          >
            {{ t('external_services.google_calendar.legacy_dismiss') }}
          </RuiButton>
        </div>
      </div>
    </div>
  </div>
</template>
