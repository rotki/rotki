<script setup lang="ts">
import { computed } from 'vue';
import HistoryEventTypeCombination from '@/modules/history/events/HistoryEventTypeCombination.vue';
import { useHistoryEventMappings } from '@/modules/history/events/mapping/use-history-event-mappings';

/** The event a rule applies to: the action it resolves to, with the type and subtype it is keyed on underneath. */
const { eventType, eventSubtype } = defineProps<{
  eventType: string;
  eventSubtype: string;
}>();

const { getEventTypeData, getHistoryEventSubTypeName, getHistoryEventTypeName } = useHistoryEventMappings();

const type = getEventTypeData(() => ({ eventSubtype, eventType }));

const typeName = computed<string>(() => getHistoryEventTypeName(eventType));
const subtypeName = computed<string>(() => getHistoryEventSubTypeName(eventSubtype));
</script>

<template>
  <div class="flex items-center gap-3">
    <HistoryEventTypeCombination :type="type" />
    <div class="flex flex-col min-w-0">
      <span
        class="text-sm font-medium text-rui-text truncate"
        data-testid="accounting-rule-action"
      >
        {{ type.label }}
      </span>
      <span
        class="text-xs text-rui-text-secondary truncate"
        :title="`${typeName} · ${subtypeName}`"
      >
        <span data-testid="accounting-rule-event-type">{{ typeName }}</span>
        <span class="inline-block align-middle mx-1.5 size-0.5 rounded-full bg-current" />
        <span data-testid="accounting-rule-event-subtype">{{ subtypeName }}</span>
      </span>
    </div>
  </div>
</template>
