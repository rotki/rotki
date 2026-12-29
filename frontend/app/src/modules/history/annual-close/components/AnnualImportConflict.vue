<script setup lang="ts">
import { RuiButton, RuiChip } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';
import { utcDateTime } from '../annual-form';
import { type KusamaRecord, type PaymentRecord, recordKey } from '../annual-imports';
import { useKusamaLabels } from '../use-kusama-labels';

const { record } = defineProps<{
  record: KusamaRecord | PaymentRecord;
}>();

const emit = defineEmits<{
  remove: [key: string];
}>();

const { t } = useI18n({ useScope: 'global' });
const kinds = useKusamaLabels();
</script>

<template>
  <div
    class="flex max-w-64 flex-col items-start gap-1 py-1 text-start text-caption whitespace-pre-wrap wrap-anywhere"
    data-testid="annual-record-conflict"
  >
    <RuiChip
      variant="tonal"
      color="warning"
      size="sm"
    >
      {{ t('history.annual_close.external.changed') }}
    </RuiChip>
    <span class="font-medium">{{ t('history.annual_close.external.earlier') }}</span>
    <template v-if="'txHash' in record">
      <span class="tabular-nums">{{ record.amount }} {{ record.asset }}</span>
      <span class="font-mono">{{ record.ref }}</span>
      <span>{{ record.location }} {{ record.txHash }}</span>
    </template>
    <template v-else>
      <span class="tabular-nums">{{ kinds[record.kind] }} {{ t('history.annual_close.external.ksm_amount', { amount: record.amount }) }}</span>
      <span v-if="record.extrinsicIndex">{{ t('history.annual_close.external.extrinsic_index', { index: record.extrinsicIndex }) }}</span>
      <span class="font-mono">{{ record.reference }}</span>
    </template>
    <span>{{ t('history.annual_close.utc_time', { time: utcDateTime(record.timestamp).replace('T', ' ') }) }}</span>
    <span>{{ record.address }}</span>
    <RuiButton
      variant="outlined"
      size="sm"
      color="error"
      data-testid="annual-remove-conflict"
      @click="emit('remove', recordKey(record))"
    >
      {{ t('history.annual_close.external.remove_earlier') }}
      <span class="sr-only">{{ 'ref' in record ? record.ref : record.reference }}</span>
    </RuiButton>
  </div>
</template>
