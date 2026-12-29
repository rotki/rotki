<script setup lang="ts">
import type { PnlBreakdowns, PnlReportSummary } from '@/modules/history/pnl/types';
import { type DataTableColumn, RuiDataTable } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { holdingTermLabels } from '@/modules/history/cost-basis/holding-term';
import { useAccountMoneyColumns } from '@/modules/history/pnl/components/use-account-money-columns';

type TermRow = NonNullable<PnlBreakdowns['byHoldingPeriod']>[number];

const { summary } = defineProps<{ summary: PnlReportSummary }>();

const { t } = useI18n({ useScope: 'global' });
const moneyColumns = useAccountMoneyColumns();

const cols = computed<DataTableColumn<TermRow>[]>(() => [
  { key: 'key', label: t('history.pnl.holding_period.term') },
  ...get(moneyColumns),
]);

const threshold = computed<string>(() => {
  const { holdingPeriodLength: count, holdingPeriodUnit } = summary.settings;
  if (!count)
    return '';

  if (holdingPeriodUnit === 'months')
    return t('history.pnl.holding_period.months', { count }, count);
  if (holdingPeriodUnit === 'days')
    return t('history.pnl.holding_period.days', { count }, count);
  return t('history.pnl.holding_period.years', { count }, count);
});
</script>

<template>
  <RuiDataTable
    v-if="summary.breakdowns.byHoldingPeriod?.length"
    data-testid="pnl-holding-period"
    :rows="summary.breakdowns.byHoldingPeriod"
    :cols="cols"
    row-attr="key"
    outlined
    dense
    hide-pagination
  >
    <template #toolbar>
      <div class="flex flex-col gap-1">
        <h2 class="font-semibold">
          {{ t('history.pnl.holding_period.title') }}
        </h2>
        <span class="text-sm text-rui-text-secondary">
          {{ t('history.pnl.holding_period.description', { threshold }) }}
        </span>
      </div>
    </template>
    <template #item.key="{ row }">
      {{ t(holdingTermLabels[row.key]) }}
    </template>
    <template
      v-for="column in moneyColumns"
      :key="column.key"
      #[`item.${column.key}`]="{ row }"
    >
      <FiatDisplay
        :value="row[column.key]"
        :currency="summary.profitCurrency"
        v-bind="column.display"
      />
    </template>
  </RuiDataTable>
</template>
