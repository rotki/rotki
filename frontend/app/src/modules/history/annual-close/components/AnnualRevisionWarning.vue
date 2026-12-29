<script setup lang="ts">
import type { RevisionConflict } from '../annual-form';
import { RuiAlert } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';

const { conflict, year } = defineProps<{
  conflict: RevisionConflict;
  year: number;
}>();

const { t } = useI18n({ useScope: 'global' });

const message = computed<string>(() => {
  const { identifier, year: staleYear } = conflict;
  if (identifier === undefined)
    return t('history.annual_close.missing_parent', { year: staleYear });
  if (conflict.changedBaseline)
    return t('history.annual_close.changed_baseline', { year: staleYear, identifier });
  if (staleYear === year)
    return t('history.annual_close.superseded', { year: staleYear, identifier });
  if (staleYear === year - 1)
    return t('history.annual_close.updated_parent', { year: staleYear, identifier });
  return t('history.annual_close.updated_ancestor', { year: staleYear, identifier, nextYear: staleYear + 1 });
});
</script>

<template>
  <RuiAlert
    type="warning"
    data-testid="annual-superseded"
  >
    {{ message }}
  </RuiAlert>
</template>
