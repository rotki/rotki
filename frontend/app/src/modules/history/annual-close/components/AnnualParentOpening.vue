<script setup lang="ts">
import type { OpeningChoice } from '../annual-form';
import { RuiButton, RuiMenuSelect } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import AnnualRevisionWarning from './AnnualRevisionWarning.vue';

const parentId = defineModel<number>();

const { busy, errors, opening, refreshing, year } = defineProps<{
  busy: boolean;
  errors: string[];
  opening: OpeningChoice;
  refreshing: boolean;
  year: number;
}>();

const emit = defineEmits<{
  refresh: [];
}>();

const { t } = useI18n({ useScope: 'global' });
const parents = computed<{ identifier: number; label: string }[]>(() => {
  const { parent } = opening;
  if (!parent)
    return [];
  const { identifier, year } = parent;
  return [{ identifier, label: t('history.annual_close.revision', { identifier, year }) }];
});
</script>

<template>
  <AnnualRevisionWarning
    v-if="opening.conflict"
    :conflict="opening.conflict"
    :year="year"
  />
  <div class="flex flex-wrap items-start gap-2">
    <RuiMenuSelect
      v-model="parentId"
      class="min-w-52 flex-1"
      :options="parents"
      key-attr="identifier"
      text-attr="label"
      :label="t('history.annual_close.parent')"
      :hint="parents.length > 0 ? t('history.annual_close.parent_hint') : opening.conflict ? undefined : t('history.annual_close.no_parents')"
      :disabled="busy || parents.length === 0"
      :error-messages="errors"
      data-testid="annual-parent"
    />
    <RuiButton
      variant="outlined"
      class="mt-1"
      :disabled="busy"
      :loading="refreshing"
      data-testid="annual-refresh-openings"
      @click="emit('refresh')"
    >
      {{ t('history.annual_close.refresh') }}
    </RuiButton>
  </div>
</template>
