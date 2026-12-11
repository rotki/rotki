<script setup lang="ts">
import type { GoogleCalendarUnresolvedLegacyEvent } from '@/modules/settings/types/google-calendar';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';

const { events, isSyncing } = defineProps<{
  events: readonly GoogleCalendarUnresolvedLegacyEvent[];
  isSyncing: boolean;
}>();

const emit = defineEmits<{
  adopt: [payload: { syncId: string; googleEventId: string; etag: string }];
  dismiss: [syncId: string];
}>();

const { t } = useI18n({ useScope: 'global' });

function onAdopt(syncId: string, googleEventId: string, etag: string | null | undefined): void {
  if (!etag)
    return;
  emit('adopt', { etag, googleEventId, syncId });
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
          <span class="text-sm font-medium text-rui-text">{{ event.entryName }}</span>
          <span class="text-xs text-rui-text-secondary">{{ event.start }}</span>
        </div>

        <div
          v-if="event.entryDescription"
          class="truncate text-xs text-rui-text-secondary"
          data-testid="google-calendar-legacy-local-description"
        >
          {{ event.entryDescription }}
        </div>

        <div
          v-for="candidate in event.candidates"
          :key="candidate.googleEventId"
          class="flex flex-wrap items-center justify-between gap-2 border-t border-rui-divider/60 pt-2"
          data-testid="google-calendar-legacy-candidate"
        >
          <div class="flex min-w-0 flex-1 flex-col gap-0.5 text-xs text-rui-text-secondary">
            <span
              v-if="candidate.description"
              class="truncate"
            >
              {{ candidate.description }}
            </span>
            <span
              v-if="candidate.location"
              class="truncate"
            >
              {{ t('external_services.google_calendar.legacy_location', { location: candidate.location }) }}
            </span>
            <span
              v-if="!candidate.description && !candidate.location"
              class="truncate italic"
            >
              {{ t('external_services.google_calendar.legacy_no_description') }}
            </span>
          </div>
          <RuiButton
            color="primary"
            size="sm"
            variant="outlined"
            data-testid="google-calendar-adopt-legacy"
            :disabled="isSyncing || !candidate.etag"
            @click="onAdopt(event.syncId, candidate.googleEventId, candidate.etag)"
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
            @click="emit('dismiss', event.syncId)"
          >
            {{ t('external_services.google_calendar.legacy_dismiss') }}
          </RuiButton>
        </div>
      </div>
    </div>
  </div>
</template>
