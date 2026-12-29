<script setup lang="ts">
import type { KusamaRecord, PaymentRecord } from '../annual-imports';
import { RuiButton, RuiCheckbox } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';

const { records, label } = defineProps<{
  label: string;
  records: PaymentRecord[] | KusamaRecord[];
}>();

const emit = defineEmits<{
  apply: [];
  clear: [];
}>();

const { t } = useI18n({ useScope: 'global' });
const confirmed = ref<boolean>(false);

function apply(): void {
  if (get(confirmed) && records.length > 0) {
    set(confirmed, false);
    emit('apply');
  }
}

watch(() => records, () => set(confirmed, false));
</script>

<template>
  <div class="flex flex-col items-start gap-2">
    <RuiCheckbox
      v-model="confirmed"
      :disabled="records.length === 0"
      color="primary"
      data-testid="annual-import-confirm"
    >
      {{ label }}
    </RuiCheckbox>
    <div class="flex flex-wrap items-center gap-2">
      <RuiButton
        :disabled="!confirmed || records.length === 0"
        color="primary"
        data-testid="annual-import-apply"
        @click="apply()"
      >
        {{ t('history.annual_close.external.apply', { count: records.length }) }}
      </RuiButton>
      <RuiButton
        variant="text"
        data-testid="annual-import-clear"
        @click="emit('clear')"
      >
        {{ t('history.annual_close.external.discard') }}
      </RuiButton>
    </div>
  </div>
</template>
