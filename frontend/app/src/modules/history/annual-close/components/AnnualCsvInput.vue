<script setup lang="ts">
import { RuiFileUpload, RuiTextArea } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { ref } from 'vue';
import { useI18n } from 'vue-i18n';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';

const csv = defineModel<string>({ required: true });
const pending = defineModel<boolean>('pending', { required: true });
defineProps<{ label: string; columns: string; errors: string[] }>();

const { t } = useI18n({ useScope: 'global' });
const file = ref<File>();
const reading = ref<boolean>(false);
const failure = ref<string>();

function resetUpload(): void {
  set(file, undefined);
  set(failure, undefined);
  set(pending, false);
}

async function readFile(value?: File): Promise<void> {
  if (get(reading))
    return;
  if (!value) {
    if (!get(failure))
      set(csv, '');
    resetUpload();
    return;
  }
  set(file, value);
  set(failure, undefined);
  set(pending, true);
  set(reading, true);
  try {
    set(csv, await value.text());
    set(pending, false);
  }
  catch {
    set(failure, t('history.annual_close.read_error', { name: value.name }));
  }
  finally {
    set(reading, false);
  }
}
</script>

<template>
  <div class="flex min-w-0 flex-col gap-2 wrap-anywhere">
    <RuiTextArea
      v-model="csv"
      :label="label"
      :hint="columns"
      :error-messages="errors"
      :disabled="reading"
      :rows="3"
      spellcheck="false"
      clearable
      @update:model-value="resetUpload()"
    />
    <RuiFileUpload
      :model-value="file"
      :aria-label="label"
      :disabled="reading"
      :loading="reading"
      accept=".csv"
      details="auto"
      @update:model-value="readFile($event)"
    />
    <FailureStrip
      v-if="failure"
      :title="label"
      :failure="failure"
    />
  </div>
</template>
