<script setup lang="ts">
import { type DataTableColumn, RuiButton, RuiCheckbox, RuiDataTable, RuiIcon, type TablePaginationData } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, shallowRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import TableSearchField from '@/modules/core/table/TableSearchField.vue';
import { utcDateTime } from '../annual-form';
import { type KusamaRecord, type PaymentRecord, recordKey } from '../annual-imports';
import { useKusamaLabels } from '../use-kusama-labels';
import AnnualImportConflict from './AnnualImportConflict.vue';

const { records, selected, locked, conflicts, senders, removable = false } = defineProps<{
  records: (PaymentRecord | KusamaRecord)[];
  selected?: Set<string>;
  locked?: Set<string>;
  conflicts?: Map<string, KusamaRecord>;
  senders?: ReadonlyMap<string, string>;
  removable?: boolean;
}>();

const emit = defineEmits<{
  remove: [key: string];
  toggle: [key: string];
}>();

defineSlots<{ default?: () => unknown }>();

interface Row {
  key: string;
  conflict?: KusamaRecord;
  source: string;
  activity: string;
  address: string;
  sender?: string;
  extrinsicIndex?: string;
  reference: string;
  txHash?: string;
  timestamp: number;
  amount: string;
  asset: string;
}

const { t } = useI18n({ useScope: 'global' });
const kinds = useKusamaLabels();
const pagination = shallowRef<TablePaginationData>({ limit: 10, page: 1, total: 0 });
const search = shallowRef<string>('');
const filter = shallowRef<'all' | 'conflict' | 'selected'>('all');
const columns = computed<DataTableColumn<Row>[]>(() => [
  { key: 'activity', label: t('history.annual_close.external.activity') },
  { key: 'reference', label: t('history.annual_close.external.journal_reference') },
  { key: 'address', label: t('common.address') },
  { align: 'end', key: 'amount', label: t('common.amount') },
  ...selected || removable ? [{ align: 'end' as const, key: 'key', label: '' }] : [],
]);
const rows = computed<Row[]>(() => records.map((record) => {
  const { address, amount, timestamp } = record;
  const common = { address, amount, key: recordKey(record), timestamp };
  if ('txHash' in record) {
    return {
      ...common,
      activity: t('history.annual_close.treatment.invoiced'),
      asset: record.asset,
      reference: record.ref,
      source: record.location,
      txHash: record.txHash,
    };
  }
  return {
    ...common,
    activity: get(kinds)[record.kind],
    asset: 'KSM',
    conflict: conflicts?.get(common.key),
    extrinsicIndex: record.extrinsicIndex,
    reference: `kusama:${record.network}:${record.kind}:${record.reference}`,
    sender: record.kind === 'receipt' ? senders?.get(record.reference) : undefined,
    source: record.network === 'relay' ? t('history.annual_close.external.relay_network') : t('history.annual_close.external.asset_hub_network'),
  };
}));
const visible = computed<Row[]>(() => {
  if (get(filter) === 'selected' && selected)
    return get(rows).filter(row => selected.has(row.key));
  if (get(filter) === 'conflict')
    return get(rows).filter(row => row.conflict);
  return get(rows);
});

watch(() => conflicts?.size, (count) => {
  if (get(filter) === 'conflict' && count === 0)
    set(filter, 'all');
});
watch([search, filter], () => set(pagination, { ...get(pagination), page: 1 }));
</script>

<template>
  <RuiDataTable
    v-model:pagination="pagination"
    :rows="visible"
    :cols="columns"
    row-attr="key"
    :search="search"
    :hide-pagination="visible.length <= 10"
    :global-items-per-page="false"
    :empty="{ description: t('history.annual_close.no_matches') }"
    dense
    outlined
    data-testid="annual-records-table"
  >
    <template #toolbar>
      <div class="flex min-w-0 flex-1 flex-wrap items-center justify-between gap-2">
        <slot />
        <RuiCheckbox
          v-if="conflicts && conflicts.size > 0"
          :model-value="filter === 'conflict'"
          color="primary"
          data-testid="annual-conflicts-only"
          @update:model-value="filter = $event ? 'conflict' : 'all'"
        >
          {{ t('history.annual_close.external.conflicts_only', { count: conflicts.size }) }}
        </RuiCheckbox>
        <RuiCheckbox
          v-if="selected"
          :model-value="filter === 'selected'"
          color="primary"
          data-testid="annual-selected-only"
          @update:model-value="filter = $event ? 'selected' : 'all'"
        >
          {{ t('history.annual_close.external.selected_only', { count: selected.size }) }}
        </RuiCheckbox>
        <TableSearchField
          v-model="search"
          data-testid="annual-records-search"
        />
      </div>
    </template>
    <template #item.activity="{ row }">
      <div class="font-medium">
        {{ row.activity }}
      </div>
      <div class="text-caption text-rui-text-secondary">
        {{ row.source }}
      </div>
    </template>
    <template #item.reference="{ row }">
      <div class="max-w-60 whitespace-normal wrap-anywhere">
        <div
          v-if="row.extrinsicIndex"
          class="text-caption font-medium tabular-nums"
          data-testid="annual-extrinsic-index"
        >
          {{ t('history.annual_close.external.extrinsic_index', { index: row.extrinsicIndex }) }}
        </div>
        <div
          class="font-mono whitespace-pre-wrap"
          data-testid="annual-journal-reference"
        >
          {{ row.reference }}
        </div>
        <span
          v-if="row.txHash"
          class="text-caption"
        >
          {{ row.txHash }}
        </span>
        <div class="text-caption text-rui-text-secondary">
          {{ t('history.annual_close.utc_time', { time: utcDateTime(row.timestamp).replace('T', ' ') }) }}
        </div>
      </div>
    </template>
    <template #item.address="{ row }">
      <span class="block max-w-48 whitespace-pre-wrap wrap-anywhere">{{ row.address }}</span>
      <template v-if="row.sender">
        <span class="mt-1 block text-caption font-medium text-rui-text-secondary">{{ t('history.annual_close.external.sender') }}</span>
        <span
          class="block max-w-48 whitespace-pre-wrap wrap-anywhere"
          data-testid="annual-receipt-sender"
        >
          {{ row.sender }}
        </span>
      </template>
    </template>
    <template #item.amount="{ row }">
      <span class="block max-w-48 tabular-nums whitespace-normal wrap-anywhere">{{ row.amount }} {{ row.asset }}</span>
    </template>
    <template #item.key="{ row }">
      <RuiButton
        v-if="removable"
        icon
        variant="text"
        :aria-label="t('history.annual_close.external.remove', { ref: row.reference })"
        data-testid="annual-remove-record"
        @click="emit('remove', row.key)"
      >
        <RuiIcon name="lu-trash-2" />
      </RuiButton>
      <AnnualImportConflict
        v-else-if="row.conflict"
        :record="row.conflict"
        @remove="emit('remove', $event)"
      />
      <span v-else-if="locked?.has(row.key)">{{ t('history.annual_close.external.included') }}</span>
      <RuiCheckbox
        v-else-if="selected"
        :model-value="selected.has(row.key)"
        color="primary"
        :aria-label="t('history.annual_close.external.choose', { ref: row.reference })"
        data-testid="annual-kusama-choose"
        @update:model-value="emit('toggle', row.key)"
      />
    </template>
  </RuiDataTable>
</template>
