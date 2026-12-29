<script setup lang="ts">
import type { AnnualChanges, ComparisonSection } from '../types';
import { bigNumberify } from '@rotki/common';
import { type DataTableColumn, RuiDataTable, type TablePaginationData } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, shallowRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay, ValueDisplay } from '@/modules/assets/amount-display/components';
import TableSearchField from '@/modules/core/table/TableSearchField.vue';
import AnnualPositionChange from './AnnualPositionChange.vue';

const { comparison, section } = defineProps<{
  comparison: AnnualChanges;
  section: ComparisonSection;
}>();

const flows = [
  { amount: 'openingAmount', cost: 'openingCost' },
  { amount: 'acquiredAmount', cost: 'acquiredCost' },
  { amount: 'disposedAmount', cost: 'disposedCost' },
] as const;

type FlowField = typeof flows[number]['amount' | 'cost'];

const moneyFields = ['cost', 'eventPnl', 'loss', 'reversal', 'outstanding', 'carry', 'pnl'] as const;

type Position = NonNullable<AnnualChanges['positions']>[number];

type Change = NonNullable<AnnualChanges['changes']>[number];

interface Row extends Partial<Position>, Partial<Record<typeof moneyFields[number] | FlowField, string>> {
  afterPrice?: string;
  afterPriceSource?: string;
  beforePrice?: string;
  beforePriceSource?: string;
  key: string;
  name?: string;
  change?: Change['change'];
  amount?: string;
}

const { t } = useI18n({ useScope: 'global' });
const search = shallowRef<string>('');
const pagination = shallowRef<TablePaginationData>({ limit: 10, page: 1, total: 0 });

const description = computed<string>(() => {
  const identifier = comparison.revisionId;
  if ('carry' in comparison) {
    return section === 'positions'
      ? t('history.annual_close.opening_position_changes', { identifier })
      : t('history.annual_close.opening_pool_changes', { identifier });
  }
  return section === 'positions'
    ? t('history.annual_close.position_changes', { identifier })
    : t('history.annual_close.value_changes', { identifier });
});

const rows = computed<Row[]>(() => {
  if (section === 'positions') {
    return (comparison.positions ?? []).map(row => ({
      ...row,
      key: JSON.stringify([row.pool, row.location, row.address, row.protocol, row.asset]),
    }));
  }
  const kind = section === 'pools' ? 'asset' : 'category';
  return (comparison.changes ?? []).filter(row => row.kind === kind).map(row => ({ ...row, key: row.name }));
});

const columns = computed<DataTableColumn<Row>[]>(() => {
  if (section === 'positions') {
    return [
      { key: 'location', label: t('common.location') },
      { key: 'asset', label: t('common.asset') },
      { align: 'end', key: 'beforeAmount', label: t('history.annual_close.before') },
      { align: 'end', key: 'afterAmount', label: t('history.annual_close.after') },
    ];
  }
  const status = { key: 'change', label: t('common.status') };
  if (section === 'categories') {
    return [
      { key: 'name', label: t('common.category') },
      status,
      { align: 'end', key: 'pnl', label: t('history.annual_close.pnl') },
    ];
  }
  const flowLabels = {
    acquiredAmount: t('history.annual_close.acquired'),
    disposedAmount: t('history.annual_close.disposed'),
    openingAmount: t('history.annual_close.opening'),
  };
  const activity: DataTableColumn<Row>[] = flows
    .filter(({ amount, cost }) => get(rows).some(row => (row[amount] ?? '0') !== '0' || (row[cost] ?? '0') !== '0'))
    .map(({ amount }) => ({ align: 'end', key: amount, label: flowLabels[amount] }));
  const valuation: DataTableColumn<Row>[] = 'carry' in comparison
    ? []
    : [
        { align: 'end', key: 'cost', label: t('history.annual_close.book_value') },
        { align: 'end', key: 'eventPnl', label: t('history.annual_close.event_pnl') },
        { align: 'end', key: 'loss', label: t('history.annual_close.loss') },
        { align: 'end', key: 'reversal', label: t('history.annual_close.reversal') },
      ];
  return [
    { key: 'name', label: t('history.annual_close.pool') },
    status,
    { align: 'end', key: 'amount', label: t('common.amount') },
    ...activity,
    ...valuation,
    { align: 'end', key: 'outstanding', label: t('history.annual_close.outstanding') },
    { align: 'end', key: 'carry', label: t('history.annual_close.carry') },
  ];
});

const labels = computed<Record<Change['change'], string>>(() => ({
  added: t('history.annual_close.change_added'),
  removed: t('history.annual_close.change_removed'),
  updated: t('history.annual_close.change_updated'),
}));

watch(search, () => set(pagination, { ...get(pagination), page: 1 }));
</script>

<template>
  <RuiDataTable
    v-model:pagination="pagination"
    :rows="rows"
    :cols="columns"
    row-attr="key"
    :search="search"
    :hide-pagination="rows.length <= 10"
    :global-items-per-page="false"
    :empty="{ description: t('history.annual_close.no_matches') }"
    dense
    outlined
    data-testid="annual-changes-table"
  >
    <template #toolbar>
      <div class="flex flex-1 flex-wrap items-center justify-between gap-2">
        <span class="text-body-2 text-rui-text-secondary">
          {{ description }}
        </span>
        <TableSearchField
          v-model="search"
          data-testid="annual-changes-search"
        />
      </div>
    </template>
    <template #item.location="{ row }">
      <div class="flex max-w-56 flex-col gap-1 whitespace-normal wrap-anywhere">
        <span>{{ row.location }}</span>
        <span v-if="row.protocol">{{ row.protocol }}</span>
        <span class="text-caption text-rui-text-secondary">{{ row.address }}</span>
      </div>
    </template>
    <template #item.asset="{ row }">
      <div class="max-w-48 whitespace-normal wrap-anywhere">
        {{ row.asset }}
        <div class="text-caption text-rui-text-secondary">
          {{ t('history.annual_close.mapped_pool', { pool: row.pool }) }}
        </div>
      </div>
    </template>
    <template #item.beforeAmount="{ row }">
      <AnnualPositionChange
        :position="row"
        before
      />
    </template>
    <template #item.afterAmount="{ row }">
      <AnnualPositionChange :position="row" />
    </template>
    <template #item.name="{ row }">
      <span class="block max-w-48 whitespace-normal wrap-anywhere">{{ row.name }}</span>
      <div
        v-if="row.beforePrice !== undefined || row.afterPrice !== undefined"
        class="max-w-64 whitespace-normal wrap-anywhere text-caption"
      >
        <div>{{ t('history.annual_close.before') }} {{ row.beforePrice || '–' }} EUR {{ row.beforePriceSource }}</div>
        <div>{{ t('history.annual_close.after') }} {{ row.afterPrice || '–' }} EUR {{ row.afterPriceSource }}</div>
      </div>
    </template>
    <template #item.change="{ row }">
      <span v-if="row.change">{{ labels[row.change] }}</span>
    </template>
    <template #item.amount="{ row }">
      <ValueDisplay
        v-if="row.amount"
        :value="bigNumberify(row.amount)"
      />
    </template>
    <template
      v-for="{ amount, cost } in flows"
      :key="amount"
      #[`item.${amount}`]="{ row }"
    >
      <div class="flex flex-col items-end">
        <ValueDisplay
          v-if="row[amount]"
          :value="bigNumberify(row[amount])"
        />
        <FiatDisplay
          v-if="row[cost]"
          :value="bigNumberify(row[cost])"
          currency="EUR"
        />
      </div>
    </template>
    <template
      v-for="field in moneyFields"
      :key="field"
      #[`item.${field}`]="{ row }"
    >
      <FiatDisplay
        v-if="row[field]"
        :value="bigNumberify(row[field])"
        currency="EUR"
        :pnl="field === 'pnl' || field === 'eventPnl'"
      />
    </template>
  </RuiDataTable>
</template>
