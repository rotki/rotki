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
        v-if="'firstChange' in comparison"
        class="wrap-anywhere"
      >
        {{ comparison.firstChange === null
          ? t('history.annual_close.journal_unchanged')
          : t('history.annual_close.first_change', { ref: comparison.firstChange }) }}
      </span>
      <span v-else>{{ t('history.annual_close.opening_effect') }}</span>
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
