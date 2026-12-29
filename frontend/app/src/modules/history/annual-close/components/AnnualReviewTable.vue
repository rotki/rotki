<script setup lang="ts">
import type { Adjustment, AnnualDetail } from '../types';
import { bigNumberify, toHumanReadable } from '@rotki/common';
import { RuiButton, RuiChip, RuiDataTable, RuiTab, RuiTabs } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay, ValueDisplay } from '@/modules/assets/amount-display/components';
import TableSearchField from '@/modules/core/table/TableSearchField.vue';
import { formatUtcDate } from '@/modules/history/pnl/pnl-period';
import { closingTimestamp, utcDateTime } from '../annual-form';
import { MONEY_FIELDS, type Row, useAnnualTable } from '../use-annual-table';
import AnnualJournalLocation from './AnnualJournalLocation.vue';

const { detail, disabled } = defineProps<{
  detail: AnnualDetail;
  disabled: boolean;
}>();

const emit = defineEmits<{
  adjust: [adjustment?: Adjustment];
}>();

const { t, locale } = useI18n({ useScope: 'global' });
const { active, modelPagination, modelSearch, modelTab, tabs } = useAnnualTable(() => detail.report);

const closing = computed<number>(() => closingTimestamp(detail.year));
const invoiced = computed<Set<string>>(() => new Set(detail.inputs.payments?.map(row => row.ref)));

function treatmentLabel(value: string): string {
  return value === 'receipt_units' ? t('history.annual_close.treatment.receipt_units') : toHumanReadable(value, 'sentence');
}

function signedUnits(value: string): string {
  return !value.startsWith('+') && bigNumberify(value).gt(0) ? `+${value}` : value;
}

/** Older snapshots lack the flags that distinguish a CSV quote or decision from an editable input. */
function canPrice(row: Row): boolean {
  if (row.canPrice !== undefined)
    return row.canPrice;
  if (row.category === 'opening' || row.priceSource === 'Adjustment' || row.priceSource === 'Carried basis' || row.priceSource === 'EUR consideration')
    return false;
  return !detail.inputs.pricesCsv || row.price === null;
}

function canOverride(row: Row): boolean {
  if (row.ref && get(invoiced).has(row.ref))
    return false;
  return row.canOverride ?? (row.category !== 'opening' && !row.ref?.endsWith(':yield') && !detail.inputs.overridesCsv);
}

function reviseInputs(row: Row): boolean {
  return !row.asset || !canPrice(row) || (row.timestamp !== undefined && !canOverride(row));
}
</script>

<template>
  <RuiDataTable
    v-model:pagination="modelPagination"
    :rows="active.rows"
    :row-attr="active.key"
    :cols="active.columns"
    :search="modelSearch"
    :hide-pagination="active.rows.length <= 10"
    :global-items-per-page="false"
    :empty="{ description: modelSearch ? t('history.annual_close.no_matches') : t('history.annual_close.empty_table', { section: active.label }) }"
    dense
    outlined
    data-testid="annual-review-table"
  >
    <template #toolbar>
      <div class="flex min-w-0 flex-1 flex-wrap items-center justify-between gap-3">
        <RuiTabs
          v-model="modelTab"
          color="primary"
          variant="segmented"
          class="max-w-full"
          :aria-label="t('history.annual_close.sections')"
          data-testid="annual-sections"
        >
          <RuiTab
            v-for="tab in tabs"
            :key="tab.key"
            :value="tab.key"
            :data-testid="`annual-tab-${tab.key}`"
          >
            {{ tab.label }} ({{ tab.count }})
          </RuiTab>
        </RuiTabs>
        <TableSearchField
          v-model="modelSearch"
          data-testid="annual-search"
        />
      </div>
    </template>

    <template #item.blocking="{ row }">
      <RuiChip
        :color="row.blocking ? 'error' : 'warning'"
        variant="tonal"
        size="sm"
      >
        {{ row.blocking ? t('history.annual_close.blocking') : t('history.annual_close.warning') }}
      </RuiChip>
    </template>
    <template #item.message="{ row }">
      <span class="whitespace-normal wrap-anywhere">{{ row.message }}</span>
      <div
        v-if="row.valueEur != null"
        class="text-caption text-rui-text-secondary"
        data-testid="annual-issue-value"
      >
        {{ t('history.annual_close.issue_value') }}
        <FiatDisplay
          :value="bigNumberify(row.valueEur)"
          currency="EUR"
        />
      </div>
    </template>
    <template #item.ref="{ row }">
      <div class="flex max-w-48 flex-col gap-1">
        <span class="font-mono whitespace-pre-wrap wrap-anywhere">{{ row.ref }}</span>
        <div
          v-if="row.matchedRef"
          class="text-caption text-rui-text-secondary whitespace-normal wrap-anywhere"
          data-testid="annual-matched-ref"
        >
          {{ t('history.annual_close.matched_ref') }}
          <span class="block font-mono whitespace-pre-wrap">{{ row.matchedRef }}</span>
        </div>
        <span
          v-if="row.timestamp !== undefined"
          class="text-caption text-rui-text-secondary whitespace-nowrap"
        >
          {{ formatUtcDate(new Date(row.timestamp * 1000), locale) }}
          {{ t('history.annual_close.utc_time', { time: utcDateTime(row.timestamp).slice(11) }) }}
        </span>
      </div>
    </template>
    <template #item.category="{ row }">
      <div class="flex min-w-32 max-w-64 flex-col gap-1 whitespace-normal wrap-anywhere">
        <span v-if="row.category">{{ treatmentLabel(row.category) }}</span>
        <span
          v-if="row.originalCategory && row.originalCategory !== row.category"
          class="text-caption text-rui-text-secondary"
          data-testid="annual-original-category"
        >
          {{ t('history.annual_close.original_category') }} {{ treatmentLabel(row.originalCategory) }}
        </span>
        <span v-if="row.treatment && row.treatment !== row.category">
          {{ treatmentLabel(row.treatment) }}
        </span>
        <span
          v-if="row.reason"
          class="font-medium"
        >
          {{ row.reason }}
        </span>
        <span
          v-if="row.notes"
          class="text-caption text-rui-text-secondary"
        >
          {{ row.notes }}
        </span>
      </div>
    </template>
    <template #item.location="{ row }">
      <AnnualJournalLocation :row="row" />
    </template>
    <template #item.asset="{ row }">
      <div class="flex min-w-20 max-w-44 flex-col items-start gap-1 whitespace-normal wrap-anywhere">
        <span>{{ row.asset }}</span>
        <span v-if="row.nativeAsset && row.nativeAsset !== row.asset">{{ row.nativeAsset }}</span>
        <span v-if="row.pool">{{ t('history.annual_close.mapped_pool', { pool: row.pool }) }}</span>
        <div
          v-if="row.receiptDelta || row.receiptProtocol || row.receiptUnderlying"
          class="flex flex-col text-caption text-rui-text-secondary"
          data-testid="annual-receipt-units"
        >
          <span v-if="row.receiptDelta">{{ t('history.annual_close.receipt_delta', { delta: signedUnits(row.receiptDelta) }) }}</span>
          <span v-if="row.receiptProtocol">{{ row.receiptProtocol }}</span>
          <span v-if="row.receiptUnderlying">{{ t('history.annual_close.receipt_underlying', { asset: row.receiptUnderlying }) }}</span>
        </div>
        <div
          v-if="row.receiptAsset || (row.wrappedAsset && row.wrappedAmount != null)"
          class="text-caption text-rui-text-secondary"
          data-testid="annual-receipt"
        >
          {{ t('history.annual_close.receipt_token', { asset: row.receiptAsset || row.wrappedAsset }) }}
          <ValueDisplay
            v-if="row.receiptAmount"
            :value="bigNumberify(row.receiptAmount)"
          />
          <ValueDisplay
            v-else-if="row.wrappedAmount"
            :value="bigNumberify(row.wrappedAmount)"
          />
        </div>
        <RuiChip
          v-if="row.depreciated"
          color="warning"
          size="xs"
          variant="tonal"
        >
          {{ t('history.annual_close.depreciated') }}
        </RuiChip>
      </div>
    </template>
    <template #item.feeBooked="{ row }">
      {{ row.feeBooked ? t('common.actions.yes') : t('common.actions.no') }}
    </template>
    <template #item.amount="{ row }">
      <ValueDisplay
        v-if="row.amount !== undefined"
        :value="bigNumberify(row.amount)"
      />
    </template>
    <template
      v-for="field in MONEY_FIELDS"
      :key="field"
      #[`item.${field}`]="{ row }"
    >
      <FiatDisplay
        v-if="row[field] != null"
        :value="bigNumberify(row[field])"
        currency="EUR"
        :pnl="field === 'pnl'"
      />
      <span
        v-else-if="field !== 'allocatedEur'"
        class="text-rui-text-secondary"
      >
        {{ t('history.annual_close.unpriced') }}
      </span>
      <div
        v-if="field === 'price' && row.priceSource"
        class="max-w-40 text-caption text-rui-text-secondary whitespace-normal wrap-anywhere"
      >
        {{ row.priceSource }}
      </div>
      <div
        v-if="field === 'loss' && row.outstanding != null"
        class="text-caption text-rui-text-secondary"
        data-testid="annual-outstanding"
      >
        {{ t('history.annual_close.outstanding') }}
        <FiatDisplay
          :value="bigNumberify(row.outstanding)"
          currency="EUR"
        />
      </div>
    </template>
    <template #item.actions="{ row }">
      <div class="flex flex-col items-end gap-1">
        <RuiButton
          v-if="row.asset && row.asset !== 'EUR' && canPrice(row)"
          color="primary"
          variant="text"
          size="sm"
          :disabled="disabled"
          data-testid="annual-set-price"
          @click="emit('adjust', { asset: row.priceAsset ?? row.asset, timestamp: row.timestamp ?? closing })"
        >
          {{ t('history.annual_close.set_price') }}
        </RuiButton>
        <RuiButton
          v-if="row.ref && row.timestamp !== undefined && canOverride(row)"
          color="primary"
          variant="text"
          size="sm"
          :disabled="disabled"
          data-testid="annual-set-treatment"
          @click="emit('adjust', { ref: row.ref })"
        >
          {{ t('history.annual_close.set_treatment') }}
        </RuiButton>
        <RuiButton
          v-if="reviseInputs(row)"
          color="primary"
          variant="text"
          size="sm"
          :disabled="disabled"
          data-testid="annual-adjust-issue"
          @click="emit('adjust')"
        >
          {{ t('history.annual_close.adjust') }}
        </RuiButton>
      </div>
    </template>
  </RuiDataTable>
</template>
