<script setup lang="ts">
import type { AnnualChanges, ComparisonSection } from '../types';
import { bigNumberify } from '@rotki/common';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, useId } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import AnnualChangesTable from './AnnualChangesTable.vue';

const { comparison } = defineProps<{ comparison: AnnualChanges }>();

interface Section {
  key: ComparisonSection;
  label: string;
  hasRows: boolean;
}

const { t } = useI18n({ useScope: 'global' });
const detailsId = useId();
const active = ref<ComparisonSection>();
const opening = computed<boolean>(() => 'carry' in comparison);

const sections = computed<Section[]>(() => {
  const { changedPools, changedPositions, changes = [], positions = [] } = comparison;
  const items: Section[] = [
    { hasRows: changes.some(row => row.kind === 'asset'), key: 'pools', label: t('history.annual_close.changed_pools', { count: changedPools }) },
  ];
  if ('changedCategories' in comparison) {
    items.push({
      hasRows: changes.some(row => row.kind === 'category'),
      key: 'categories',
      label: t('history.annual_close.changed_categories', { count: comparison.changedCategories }),
    });
  }
  if (changedPositions !== undefined || positions.length > 0) {
    items.push({
      hasRows: positions.length > 0,
      key: 'positions',
      label: t('history.annual_close.changed_positions', { count: changedPositions ?? positions.length }),
    });
  }
  return items;
});

const invoiceFields = computed(() => [
  { key: 'Date', label: t('history.annual_close.invoice_date') },
  { key: 'Amount', label: t('history.annual_close.invoice_amount') },
  { key: 'Currency', label: t('history.annual_close.invoice_currency') },
  { key: 'BookedEur', label: t('history.annual_close.booked_eur') },
  { key: 'AllocatedEur', label: t('history.annual_close.allocated_eur') },
  { key: 'FeeBooked', label: t('history.annual_close.fee_booked') },
  { key: 'SettlementEur', label: t('history.annual_close.settlement_eur') },
  { key: 'ReviewReason', label: t('history.annual_close.settlement_review') },
  { key: 'Difference', label: t('history.annual_close.difference') },
] as const);

function invoiceValue(value: string | boolean | null | undefined): string {
  if (typeof value === 'boolean')
    return value ? t('common.actions.yes') : t('common.actions.no');
  return value ?? '-';
}

function toggle(section: ComparisonSection): void {
  set(active, get(active) === section ? undefined : section);
}
</script>

<template>
  <div
    class="flex min-w-0 flex-col gap-3"
    :class="{ 'border-t border-default pt-3': !opening }"
    :data-testid="opening ? 'annual-opening-summary' : 'annual-comparison'"
  >
    <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-body-2 text-rui-text-secondary">
      <div class="flex flex-wrap items-baseline gap-x-2 font-medium text-rui-text">
        {{ opening
          ? t('history.annual_close.opening_delta', { identifier: comparison.revisionId })
          : t('history.annual_close.pnl_change', { identifier: comparison.revisionId }) }}
        <FiatDisplay
          :value="bigNumberify('carry' in comparison ? comparison.carry : comparison.totalPnl)"
          currency="EUR"
          :pnl="!opening"
        />
      </div>
      <template
        v-for="section in sections"
        :key="section.key"
      >
        <RuiButton
          v-if="section.hasRows"
          variant="text"
          size="sm"
          color="primary"
          :aria-controls="detailsId"
          :aria-expanded="active === section.key"
          :data-testid="opening ? `annual-opening-${section.key}` : `annual-changes-${section.key}`"
          @click="toggle(section.key)"
        >
          {{ section.label }}
          <template #append>
            <RuiIcon
              :name="active === section.key ? 'lu-chevron-up' : 'lu-chevron-down'"
              size="16"
            />
          </template>
        </RuiButton>
        <span v-else>{{ section.label }}</span>
      </template>
      <span
        v-if="'firstChange' in comparison && (comparison.firstChange !== null || !comparison.settlements?.length)"
        class="wrap-anywhere"
      >
        {{ comparison.firstChange === null
          ? t('history.annual_close.journal_unchanged')
          : t('history.annual_close.first_change', { ref: comparison.firstChange }) }}
      </span>
      <span v-else-if="opening">{{ t('history.annual_close.opening_effect') }}</span>
      <span
        v-if="'firstEvidenceChange' in comparison && comparison.firstEvidenceChange"
        class="wrap-anywhere"
      >
        {{ t('history.annual_close.first_evidence_change', { ref: comparison.firstEvidenceChange }) }}
      </span>
    </div>
    <div
      v-for="mapping in comparison.mappings"
      :key="mapping.asset"
      class="text-body-2 wrap-anywhere"
      data-testid="annual-mapping-change"
    >
      {{ t('history.annual_close.mapping_change', { asset: mapping.asset, before: mapping.before, after: mapping.after }) }}
    </div>
    <div
      v-if="'settlements' in comparison && comparison.settlements?.length"
      class="flex flex-col gap-2 text-body-2"
    >
      <strong>{{ t('history.annual_close.settlement_changes') }}</strong>
      <div
        v-for="change in comparison.settlements"
        :key="change.ref"
        class="grid gap-1 wrap-anywhere md:grid-cols-3"
        data-testid="annual-settlement-change"
      >
        <span>{{ change.ref }}</span>
        <div
          v-for="side in (['before', 'after'] as const)"
          :key="side"
        >
          <div>{{ side === 'before' ? t('history.annual_close.before') : t('history.annual_close.after') }} {{ change[`${side}Invoice`] ?? '-' }}</div>
          <template v-if="change[`${side}Invoice`]">
            <div
              v-for="{ key, label } in invoiceFields"
              :key="key"
              :class="{ 'font-medium text-rui-primary': change[`before${key}`] !== change[`after${key}`] }"
            >
              {{ label }} {{ invoiceValue(change[`${side}${key}`]) }}
            </div>
          </template>
        </div>
      </div>
    </div>
    <div
      :id="detailsId"
      :hidden="!active"
    >
      <AnnualChangesTable
        v-if="active"
        :key="active"
        :section="active"
        :comparison="comparison"
      />
    </div>
  </div>
</template>
