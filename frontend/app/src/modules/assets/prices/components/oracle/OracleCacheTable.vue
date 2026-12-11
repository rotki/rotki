<script setup lang="ts">
import type { OracleCacheMeta } from '@/modules/assets/prices/price-types';
import type { RowDeleteQuestion } from '@/modules/shell/components/row-delete-question';
import { type DataTableColumn, RuiDataTable } from '@rotki/ui-library';
import { computed, toRef } from 'vue';
import { useI18n } from 'vue-i18n';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import { useTableEmptyState } from '@/modules/core/table/use-table-empty-state';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';
import RowActions from '@/modules/shell/components/RowActions.vue';

type CacheRow = OracleCacheMeta & { id: number };

const { deleteConfirm, disabled = false, error, loading = false, rows } = defineProps<{
  /** What a row's delete button asks; `delete` is emitted once the user confirms. */
  deleteConfirm: (entry: CacheRow) => RowDeleteQuestion;
  disabled?: boolean;
  /** why the caches could not be listed, named in place of the empty text */
  error?: unknown;
  loading?: boolean;
  rows: CacheRow[];
}>();

const emit = defineEmits<{
  delete: [entry: CacheRow];
}>();

defineSlots<{
  /** Controls in the table's toolbar, above the rows. */
  toolbar?: () => any;
}>();

const { t } = useI18n({ useScope: 'global' });

const emptyState = useTableEmptyState({
  error: toRef(() => error),
  fallback: () => ({ label: t('oracle_prices.cache.dialog.empty') }),
});

const columns = computed<DataTableColumn<CacheRow>[]>(() => [
  {
    key: 'fromAsset',
    label: t('oracle_prices.cache.headers.from_asset'),
  },
  {
    key: 'toAsset',
    label: t('oracle_prices.cache.headers.to_asset'),
  },
  // one line per date, so a row is as tall as its two-line assets rather than its wrapped dates
  {
    cellClass: 'whitespace-nowrap',
    key: 'fromTimestamp',
    label: t('oracle_prices.cache.headers.from_date'),
  },
  {
    cellClass: 'whitespace-nowrap',
    key: 'toTimestamp',
    label: t('oracle_prices.cache.headers.to_date'),
  },
  {
    align: 'end',
    class: 'w-12',
    key: 'actions',
    label: '',
  },
]);
</script>

<template>
  <RuiDataTable
    dense
    :cols="columns"
    :loading="loading"
    :rows="rows"
    row-attr="id"
    :empty="emptyState"
    outlined
    data-testid="oracle-cache-table"
  >
    <template #toolbar>
      <slot name="toolbar" />
    </template>
    <template #item.fromAsset="{ row }">
      <div class="max-w-56">
        <AssetDetails :asset="row.fromAsset" />
      </div>
    </template>
    <template #item.toAsset="{ row }">
      <div class="max-w-56">
        <AssetDetails :asset="row.toAsset" />
      </div>
    </template>
    <template #item.fromTimestamp="{ row }">
      <DateDisplay :timestamp="Number(row.fromTimestamp)" />
    </template>
    <template #item.toTimestamp="{ row }">
      <DateDisplay :timestamp="Number(row.toTimestamp)" />
    </template>
    <template #item.actions="{ row }">
      <RowActions
        align="end"
        no-edit
        :disabled="disabled"
        :delete-tooltip="t('oracle_prices.cache.delete.tooltip')"
        :delete-confirm="deleteConfirm(row)"
        @delete-click="emit('delete', row)"
      />
    </template>
  </RuiDataTable>
</template>
