<script setup lang="ts">
import type { PnlAccount, PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { type DataTableColumn, RuiAlert, RuiChip, RuiDataTable, RuiIcon, RuiTableRowExpander, type TablePaginationData } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import BucketAccount from '@/modules/history/balances/BucketAccount.vue';
import { IssueKind } from '@/modules/history/data-issues/constants';
import { DataIssuesFilterKeys } from '@/modules/history/data-issues/data-issue-filter-keys';
import { dataIssuesRoute } from '@/modules/history/data-issues/transforms';
import { pnlIssueQuery } from '@/modules/history/data-issues/use-data-issues-pnl-scope';
import PnlAccountAssets from '@/modules/history/pnl/components/PnlAccountAssets.vue';
import PnlActionLink from '@/modules/history/pnl/components/PnlActionLink.vue';
import PnlHoldingPeriod from '@/modules/history/pnl/components/PnlHoldingPeriod.vue';
import PnlTransfersNote from '@/modules/history/pnl/components/PnlTransfersNote.vue';
import { useAccountMoneyColumns } from '@/modules/history/pnl/components/use-account-money-columns';
import { useCostBasisMethod } from '@/modules/settings/accounting/use-cost-basis-method';
import { SettingsHighlightIds } from '@/modules/settings/setting-highlight-ids';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';
import LocationIcon from '@/modules/shell/components/display/LocationIcon.vue';

const { disabled, filter, summary } = defineProps<{
  disabled: boolean;
  filter?: PnlSummaryFilter;
  summary: PnlReportSummary;
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatMethod } = useCostBasisMethod();

const open = ref<boolean>(true);
const active = ref<string>();
const pagination = ref<TablePaginationData>({ limit: 10, page: 1, total: 0 });

const wallet = computed<boolean>(() => summary.settings.walletBasedCostTracking);
const france = computed<boolean>(() => summary.method === CostBasisMethod.FRANCE);
const basisHint = computed<string>(() => {
  if (get(france))
    return t('history.pnl.cost_basis.france_hint');
  return get(wallet) ? t('history.pnl.cost_basis.wallet_hint') : t('history.pnl.cost_basis.global_hint');
});
const missingHint = computed<string>(() => {
  if (get(france))
    return t('history.pnl.cost_basis.missing_france');
  return get(wallet) ? t('history.pnl.cost_basis.missing') : t('history.pnl.cost_basis.missing_global');
});
const rows = computed<PnlAccount[]>(() => summary.breakdowns.byAccount ?? []);
const expanded = computed<PnlAccount[]>(() => disabled ? [] : get(rows).filter(row => row.key === get(active)));
const missing = computed<number>(() => summary.health.openDataIssues.byKind[IssueKind.MISSING_COST_BASIS] ?? 0);
const issuesRoute = computed(() => dataIssuesRoute({
  [DataIssuesFilterKeys.KIND]: IssueKind.MISSING_COST_BASIS,
  ...pnlIssueQuery(filter),
}));

const moneyColumns = useAccountMoneyColumns();
const cols = computed<DataTableColumn<PnlAccount>[]>(() => [
  { key: 'location', label: t('history.pnl.cost_basis.account') },
  ...get(moneyColumns),
]);

function toggle(key: string): void {
  set(active, get(active) === key ? undefined : key);
}

watch(rows, (accounts) => {
  set(active, undefined);
  set(pagination, { ...get(pagination), page: 1, total: accounts.length });
}, { immediate: true });
</script>

<template>
  <PnlHoldingPeriod :summary="summary" />
  <section
    v-if="rows.length > 0"
    class="flex flex-col gap-2"
    data-testid="pnl-cost-basis"
  >
    <div class="flex items-center justify-between flex-wrap gap-2">
      <button
        type="button"
        class="flex items-center gap-2 text-base font-semibold focus-visible:focus-ring"
        :aria-expanded="open"
        data-testid="pnl-cost-basis-toggle"
        @click="open = !open"
      >
        <RuiIcon
          :name="open ? 'lu-chevron-down' : 'lu-chevron-right'"
          size="18"
        />
        {{ t('history.pnl.cost_basis.details') }}
        <FiatDisplay
          :value="summary.totals.basisRemoved"
          :currency="summary.profitCurrency"
        />
      </button>
      <PnlActionLink
        :to="{ name: '/settings/accounting/', hash: `#${france ? SettingsHighlightIds.COST_BASIS_METHOD : SettingsHighlightIds.WALLET_BASED_COST_TRACKING}` }"
        :disabled="disabled"
        data-testid="pnl-cost-basis-settings"
      >
        {{ [formatMethod(summary.method), wallet ? t('history.pnl.cost_basis.wallet') : t('history.pnl.cost_basis.global')].join(' · ') }}
      </PnlActionLink>
    </div>
    <RuiDataTable
      v-if="open"
      v-model:pagination="pagination"
      :rows="rows"
      :cols="cols"
      :expanded="expanded"
      :global-items-per-page="false"
      :hide-pagination="rows.length <= 10"
      row-attr="key"
      outlined
      dense
      single-expand
    >
      <template #toolbar>
        <span class="text-sm text-rui-text-secondary">
          {{ basisHint }}
        </span>
      </template>
      <template
        v-if="missing"
        #status
      >
        <RuiAlert type="warning">
          {{ missingHint }}
          <PnlActionLink
            :to="issuesRoute"
            :disabled="disabled"
          >
            {{ t('history.pnl.health.inspect_data_issues') }}
          </PnlActionLink>
        </RuiAlert>
      </template>
      <template #item.location="{ row }">
        <div class="flex flex-wrap items-center gap-2">
          <LocationIcon
            :item="row.location"
            horizontal
            size="20px"
          />
          <BucketAccount
            v-if="row.locationLabel"
            :location="row.location"
            :account="row.locationLabel"
          />
          <RuiChip
            v-if="row.numUnpricedEvents"
            size="xs"
            color="warning"
            variant="tonal"
          >
            {{ t('history.pnl.kpi.unpriced_count', { count: row.numUnpricedEvents }, row.numUnpricedEvents) }}
          </RuiChip>
        </div>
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
      <template #item.expand="{ row }">
        <RuiTableRowExpander
          :disabled="disabled"
          :expanded="active === row.key && !disabled"
          data-testid="pnl-account-expand"
          @click="toggle(row.key)"
        />
      </template>
      <template #expanded-item="{ row }">
        <PnlAccountAssets
          v-if="!disabled"
          :key="row.key"
          :account="row"
          :currency="summary.profitCurrency"
          :filter="filter"
        />
      </template>
      <template #tfoot>
        <tr class="border-t border-rui-divider bg-rui-grey-50 dark:bg-rui-grey-900 font-semibold">
          <td class="px-3 py-2">
            {{ t('history.pnl.breakdown.period_total') }}
          </td>
          <td
            v-for="column in moneyColumns"
            :key="column.key"
            class="px-3 py-2 text-right"
          >
            <FiatDisplay
              :value="summary.totals[column.key]"
              :currency="summary.profitCurrency"
              :pnl="column.display.pnl"
            />
          </td>
          <td />
        </tr>
      </template>
    </RuiDataTable>
  </section>
  <PnlTransfersNote
    :applied-rules="summary.appliedRules"
    :disabled="disabled"
    :filter="filter"
    :profit-currency="summary.profitCurrency"
    :total-pnl="summary.totals.totalPnl"
  />
</template>
