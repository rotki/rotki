<script setup lang="ts">
import type { KusamaRecord, PaymentRecord } from '../annual-imports';
import { RuiButton } from '@rotki/ui-library';
import { computed, ref, useId } from 'vue';
import { useI18n } from 'vue-i18n';
import ConfirmPopover from '@/modules/shell/components/ConfirmPopover.vue';
import AnnualRecordsTable from './AnnualRecordsTable.vue';

const { payments = [], kusama = [], editable = false, clearOnly = false } = defineProps<{
  clearOnly?: boolean;
  editable?: boolean;
  payments?: PaymentRecord[];
  kusama?: KusamaRecord[];
}>();

const emit = defineEmits<{
  clear: [];
  remove: [key: string];
}>();

const { t } = useI18n({ useScope: 'global' });
const detailsId = useId();
const open = ref<boolean>(false);
const records = computed<(PaymentRecord | KusamaRecord)[]>(() => [...payments, ...kusama]);
</script>

<template>
  <div
    v-if="records.length > 0"
    class="flex min-w-0 flex-col gap-2"
    data-testid="annual-included"
  >
    <div class="flex flex-wrap items-center gap-2">
      <RuiButton
        variant="text"
        color="primary"
        :aria-expanded="open"
        :aria-controls="detailsId"
        data-testid="annual-review-imports"
        @click="open = !open"
      >
        {{ t('history.annual_close.external.review', { payments: payments.length, kusama: kusama.length }) }}
      </RuiButton>
      <ConfirmPopover
        v-if="editable"
        :question="{ message: t('history.annual_close.external.clear_confirm'), confirmLabel: t('history.annual_close.external.clear_all') }"
        @confirm="emit('clear')"
      >
        <template #activator="{ attrs }">
          <RuiButton
            v-bind="attrs"
            color="error"
            variant="text"
            size="sm"
            data-testid="annual-clear-included"
          >
            {{ t('history.annual_close.external.clear_all') }}
          </RuiButton>
        </template>
      </ConfirmPopover>
    </div>
    <div
      :id="detailsId"
      :hidden="!open"
    >
      <AnnualRecordsTable
        v-if="open"
        :records="records"
        :removable="editable && !clearOnly"
        @remove="emit('remove', $event)"
      />
    </div>
  </div>
</template>
