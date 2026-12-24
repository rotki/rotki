<script setup lang="ts">
import type { PnlAccount, PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { type DataTableColumn, RuiAlert, RuiChip, RuiDataTable, RuiIcon, RuiTableRowExpander, type TablePaginationData } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import BucketAccount from '@/modules/history/balances/BucketAccount.vue';
import { IssueKind } from '@/modules/history/data-issues/constants';
import { DataIssuesFilterKeys, DataIssuesPnlScopeKeys } from '@/modules/history/data-issues/data-issue-filter-keys';
import { dataIssuesRoute } from '@/modules/history/data-issues/transforms';
import PnlAccountAssets from '@/modules/history/pnl/components/PnlAccountAssets.vue';
import PnlActionLink from '@/modules/history/pnl/components/PnlActionLink.vue';
import PnlTransfersNote from '@/modules/history/pnl/components/PnlTransfersNote.vue';
import { SettingsHighlightIds } from '@/modules/settings/setting-highlight-ids';
import LocationIcon from '@/modules/shell/components/display/LocationIcon.vue';

const { disabled, filter, summary } = defineProps<{
  disabled: boolean;
  filter?: PnlSummaryFilter;
  summary: PnlReportSummary;
}>();

const { t } = useI18n({ useScope: 'global' });

const open = ref<boolean>(true);
const active = ref<string>();
const pagination = ref<TablePaginationData>({ limit: 10, page: 1, total: 0 });

const wallet = computed<boolean>(() => summary.settings.walletBasedCostTracking);
const rows = computed<PnlAccount[]>(() => summary.breakdowns.byAccount ?? []);
const expanded = computed<PnlAccount[]>(() => disabled ? [] : get(rows).filter(row => row.key === get(active)));
const missing = computed<number>(() => summary.health.openDataIssues.byKind[IssueKind.MISSING_COST_BASIS] ?? 0);
const issuesRoute = computed(() => dataIssuesRoute({
  [DataIssuesFilterKeys.KIND]: IssueKind.MISSING_COST_BASIS,
  [DataIssuesPnlScopeKeys.SCOPE]: 'true',
  ...(filter?.fromTimestamp !== undefined ? { [DataIssuesPnlScopeKeys.START]: String(filter.fromTimestamp) } : {}),
  ...(filter?.toTimestamp !== undefined ? { [DataIssuesPnlScopeKeys.END]: String(filter.toTimestamp) } : {}),
}));

const amounts = ['proceeds', 'basisRemoved', 'totalPnl'] as const;
const cols = computed<DataTableColumn<PnlAccount>[]>(() => [
  { key: 'location', label: t('history.pnl.cost_basis.account') },
  { align: 'end', key: 'proceeds', label: t('history.pnl.breakdown.columns.proceeds') },
  { align: 'end', key: 'basisRemoved', label: t('history.pnl.breakdown.columns.cost_basis') },
  { align: 'end', key: 'totalPnl', label: t('history.pnl.breakdown.columns.total_pnl') },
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
        :to="{ name: '/settings/accounting/', hash: `#${SettingsHighlightIds.WALLET_BASED_COST_TRACKING}` }"
        :disabled="disabled"
        data-testid="pnl-cost-basis-settings"
      >
        {{ [summary.method.toUpperCase(), wallet ? t('history.pnl.cost_basis.wallet') : t('history.pnl.cost_basis.global')].join(' · ') }}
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
          {{ wallet ? t('history.pnl.cost_basis.wallet_hint') : t('history.pnl.cost_basis.global_hint') }}
        </span>
      </template>
      <template
        v-if="missing"
        #status
      >
        <RuiAlert type="warning">
          {{ wallet ? t('history.pnl.cost_basis.missing') : t('history.pnl.cost_basis.missing_global') }}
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
        v-for="field in amounts"
        :key="field"
        #[`item.${field}`]="{ row }"
      >
        <FiatDisplay
          :value="row[field]"
          :currency="summary.profitCurrency"
          :pnl="field === 'totalPnl'"
          :class="{ 'font-semibold': field === 'basisRemoved' }"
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
            v-for="field in amounts"
            :key="field"
            class="px-3 py-2 text-right"
          >
            <FiatDisplay
              :value="summary.totals[field]"
              :currency="summary.profitCurrency"
              :pnl="field === 'totalPnl'"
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
