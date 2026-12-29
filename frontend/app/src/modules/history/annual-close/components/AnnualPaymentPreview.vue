<script setup lang="ts">
import type { PaymentPreview, PaymentRecord } from '../annual-imports';
import { type DataTableColumn, RuiAlert, RuiButton, RuiChip, RuiDataTable, RuiMenuSelect, type TablePaginationData } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, shallowReactive, shallowRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import TableSearchField from '@/modules/core/table/TableSearchField.vue';
import { utcDateTime } from '../annual-form';
import { type Candidate, paymentDecision, type PaymentReview, type PaymentRow, type PaymentStatus, reviewPayments } from '../payment-review';
import AnnualImportConfirm from './AnnualImportConfirm.vue';
import AnnualImportConflict from './AnnualImportConflict.vue';

const { included, manual, preview } = defineProps<{
  included: PaymentRecord[];
  manual: Set<string>;
  preview: PaymentPreview;
}>();

const emit = defineEmits<{
  apply: [records: PaymentRecord[]];
  clear: [];
  remove: [key: string];
}>();

type Filter = PaymentStatus | 'all' | 'selected';

const { t } = useI18n({ useScope: 'global' });
const selection = shallowReactive(new Map<string, PaymentRecord>());
const search = shallowRef<string>('');
const filter = shallowRef<Filter>('all');
const pagination = shallowRef<TablePaginationData>({ limit: 10, page: 1, total: 0 });

const review = computed<PaymentReview>(() => reviewPayments(preview.payments, included, manual));
const selected = computed<PaymentRecord[]>(() => [...selection.values()]);
const taken = computed<Set<string>>(() => new Set(get(selected).map(record => record.ref)));
const labels = computed<Record<PaymentStatus, string>>(() => ({
  ambiguous: t('history.annual_close.external.ambiguous'),
  conflict: t('history.annual_close.external.changed'),
  duplicate: t('history.annual_close.external.duplicate'),
  exact: t('history.annual_close.external.exact'),
  included: t('history.annual_close.external.included'),
  manual: t('history.annual_close.external.manual'),
  unmatched: t('history.annual_close.external.unmatched'),
}));
const filters = computed<{ label: string; value: Filter }[]>(() => {
  const { counts } = get(review);
  const statuses: PaymentStatus[] = ['exact', 'ambiguous', 'conflict', 'duplicate', 'unmatched', 'manual', 'included'];
  return [
    { label: t('history.annual_close.external.all', { count: get(review).rows.length }), value: 'all' },
    { label: t('history.annual_close.external.selected', { count: selection.size }), value: 'selected' },
    ...statuses.map(value => ({ label: `${get(labels)[value]} (${counts[value]})`, value })),
  ];
});
const columns = computed<DataTableColumn<PaymentRow>[]>(() => [
  { key: 'status', label: t('common.status') },
  { key: 'txHash', label: t('history.annual_close.external.transaction') },
  { key: 'candidates', label: t('history.annual_close.external.receipts') },
]);
const rows = computed<PaymentRow[]>(() => {
  const status = get(filter);
  const term = get(search).trim().toLowerCase();
  return get(review).rows.filter((row) => {
    if (status !== 'all' && (status === 'selected' ? !selection.has(row.key) : status !== row.status))
      return false;
    return !term || row.txHash.toLowerCase().includes(term) || row.location.toLowerCase().includes(term)
      || row.candidates.some(item => [item.ref, item.address, item.asset, item.amount].some(value => value.toLowerCase().includes(term)));
  });
});

function isSelected(row: PaymentRow, candidate: Candidate): boolean {
  return selection.get(row.key)?.ref === candidate.ref;
}

function unavailable(row: PaymentRow, candidate: Candidate): boolean {
  return row.status === 'included' || row.status === 'conflict' || get(review).blocked.has(candidate.ref)
    || (get(taken).has(candidate.ref) && !isSelected(row, candidate));
}

function choose(row: PaymentRow, candidate: Candidate): void {
  if (unavailable(row, candidate))
    return;
  if (isSelected(row, candidate))
    selection.delete(row.key);
  else
    selection.set(row.key, paymentDecision(row, candidate));
}

function selectExact(): void {
  for (const row of get(review).rows) {
    if (row.status === 'exact')
      selection.set(row.key, paymentDecision(row, row.candidates[0]));
  }
}

watch(review, ({ counts }) => {
  selection.clear();
  if (get(filter) === 'conflict' && counts.conflict === 0)
    set(filter, 'all');
});
watch([filter, search], () => set(pagination, { ...get(pagination), page: 1 }));
</script>

<template>
  <div class="flex min-w-0 flex-col gap-3">
    <p
      class="text-body-2"
      data-testid="annual-payment-counts"
    >
      {{ t('history.annual_close.external.payment_counts', {
        exact: review.counts.exact,
        ambiguous: review.counts.ambiguous,
        unmatched: review.counts.unmatched,
        duplicates: review.duplicates,
        skipped: preview.skipped,
        invalid: preview.invalid,
      }) }}
    </p>
    <p class="text-body-2 text-rui-text-secondary">
      {{ t('history.annual_close.external.match_hint') }}
    </p>
    <RuiAlert
      v-if="review.counts.conflict"
      type="warning"
      data-testid="annual-import-conflict"
    >
      {{ t('history.annual_close.external.conflict_hint', { count: review.counts.conflict }) }}
    </RuiAlert>
    <RuiDataTable
      v-model:pagination="pagination"
      :rows="rows"
      :cols="columns"
      row-attr="key"
      :hide-pagination="rows.length <= 10"
      :global-items-per-page="false"
      :empty="{ description: t('history.annual_close.no_matches') }"
      dense
      outlined
      data-testid="annual-payment-preview"
    >
      <template #toolbar>
        <div class="flex min-w-0 flex-1 flex-wrap items-center gap-2">
          <RuiButton
            variant="outlined"
            color="primary"
            size="sm"
            :disabled="!review.counts.exact"
            data-testid="annual-select-exact"
            @click="selectExact()"
          >
            {{ t('history.annual_close.external.select_exact', { count: review.counts.exact }) }}
          </RuiButton>
          <RuiButton
            variant="text"
            size="sm"
            :disabled="selection.size === 0"
            data-testid="annual-deselect-payments"
            @click="selection.clear()"
          >
            {{ t('history.annual_close.external.deselect') }}
          </RuiButton>
          <RuiMenuSelect
            v-model="filter"
            class="w-56"
            :options="filters"
            key-attr="value"
            text-attr="label"
            :label="t('common.status')"
            details="hidden"
            dense
            data-testid="annual-payment-filter"
          />
          <TableSearchField
            v-model="search"
            data-testid="annual-payment-search"
          />
        </div>
      </template>
      <template #item.status="{ row }">
        <AnnualImportConflict
          v-if="row.conflict"
          :record="row.conflict"
          @remove="emit('remove', $event)"
        />
        <RuiChip
          v-else
          variant="tonal"
          :color="row.status === 'exact' ? 'success' : 'info'"
          size="sm"
        >
          {{ labels[row.status] }}
        </RuiChip>
        <div
          v-if="row.occurrences > 1"
          class="text-caption text-rui-text-secondary"
        >
          {{ t('history.annual_close.external.occurrences', { count: row.occurrences }) }}
        </div>
      </template>
      <template #item.txHash="{ row }">
        <div class="max-w-60 whitespace-normal wrap-anywhere">
          {{ row.location }}
          <div class="font-mono text-caption">
            {{ row.txHash }}
          </div>
        </div>
      </template>
      <template #item.candidates="{ row }">
        <span
          v-if="row.candidates.length === 0"
          class="text-body-2 text-rui-text-secondary"
          data-testid="annual-no-receipt"
        >
          {{ t('history.annual_close.external.no_receipt') }}
        </span>
        <div
          v-for="candidate in row.candidates"
          :key="candidate.ref"
          class="flex flex-wrap items-center justify-between gap-2 py-1"
        >
          <div class="max-w-80 whitespace-normal wrap-anywhere">
            <div class="font-medium tabular-nums">
              {{ candidate.amount }} {{ candidate.asset }}
            </div>
            <div class="font-mono text-caption whitespace-pre-wrap">
              {{ candidate.ref }}
            </div>
            <div>
              {{ t('history.annual_close.utc_time', { time: utcDateTime(candidate.timestamp).replace('T', ' ') }) }}
            </div>
            <div class="text-caption whitespace-pre-wrap text-rui-text-secondary">
              {{ candidate.address }}
            </div>
          </div>
          <RuiButton
            :variant="isSelected(row, candidate) ? 'default' : 'outlined'"
            color="primary"
            size="sm"
            :aria-label="t('history.annual_close.external.choose', { ref: candidate.ref })"
            :aria-pressed="isSelected(row, candidate)"
            :disabled="unavailable(row, candidate)"
            data-testid="annual-payment-choose"
            @click="choose(row, candidate)"
          >
            {{ isSelected(row, candidate) ? t('history.annual_close.external.chosen') : t('history.annual_close.external.select') }}
          </RuiButton>
        </div>
      </template>
    </RuiDataTable>
    <AnnualImportConfirm
      :records="selected"
      :label="t('history.annual_close.external.invoiced')"
      @apply="emit('apply', selected)"
      @clear="emit('clear')"
    />
  </div>
</template>
