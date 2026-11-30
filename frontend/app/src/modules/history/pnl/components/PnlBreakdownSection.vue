<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlBreakdownRow, PnlBreakdowns } from '@/modules/history/pnl/types';
import { toHumanReadable } from '@rotki/common';
import {
  type DataTableColumn,
  RuiChip,
  RuiDataTable,
  RuiIcon,
  RuiTab,
  RuiTabs,
  type TablePaginationData,
} from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import TableFrame from '@/modules/core/table/TableFrame.vue';
import {
  buildBreakdownInspectRoute,
  CATEGORY_META,
  formatMonthKey,
  isPnlEventCategory,
  PnlBreakdownTab,
  type PnlBreakdownTotals,
  sumBreakdownRows,
} from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import LocationIcon from '@/modules/shell/components/display/LocationIcon.vue';

const { breakdowns, fromTimestamp, profitCurrency, toTimestamp } = defineProps<{
  breakdowns: PnlBreakdowns;
  profitCurrency: string;
  fromTimestamp?: number;
  toTimestamp?: number;
}>();

const { t } = useI18n({ useScope: 'global' });

const activeTab = ref<PnlBreakdownTab>(PnlBreakdownTab.CATEGORY);

const activeRows = computed<readonly PnlBreakdownRow[]>(() => {
  switch (get(activeTab)) {
    case PnlBreakdownTab.ASSET:
      return breakdowns.byAsset;
    case PnlBreakdownTab.LOCATION:
      return breakdowns.byLocation;
    case PnlBreakdownTab.MONTH:
      return breakdowns.byMonth;
    case PnlBreakdownTab.CATEGORY:
    default:
      return breakdowns.byCategory;
  }
});

const totals = computed<PnlBreakdownTotals>(() => sumBreakdownRows(get(activeRows)));

/** Single page covering every rendered row so RuiDataTable does not clip past 10 rows. */
const wholeTable = computed<TablePaginationData>(() => ({
  limit: Math.max(get(activeRows).length, 1),
  page: 1,
  total: get(activeRows).length,
}));

const keyColumnLabel = computed<string>(() => {
  switch (get(activeTab)) {
    case PnlBreakdownTab.ASSET:
      return t('history.pnl.breakdown.columns.asset');
    case PnlBreakdownTab.LOCATION:
      return t('history.pnl.breakdown.columns.location');
    case PnlBreakdownTab.MONTH:
      return t('history.pnl.breakdown.columns.month');
    case PnlBreakdownTab.CATEGORY:
    default:
      return t('history.pnl.breakdown.columns.category');
  }
});

const cols = computed<DataTableColumn<PnlBreakdownRow>[]>(() => [
  { class: 'min-w-48', key: 'key', label: get(keyColumnLabel) },
  { align: 'end', class: 'whitespace-nowrap', key: 'numEvents', label: t('history.pnl.breakdown.columns.events') },
  { align: 'end', class: 'whitespace-nowrap', key: 'proceeds', label: t('history.pnl.breakdown.columns.proceeds') },
  { align: 'end', class: 'whitespace-nowrap', key: 'basisRemoved', label: t('history.pnl.breakdown.columns.cost_basis') },
  { align: 'end', class: 'whitespace-nowrap', key: 'taxfreePnl', label: t('history.pnl.breakdown.columns.taxfree_pnl') },
  { align: 'end', class: 'whitespace-nowrap', key: 'realizedPnl', label: t('history.pnl.breakdown.columns.taxable_pnl') },
  { align: 'end', class: 'whitespace-nowrap', key: 'totalPnl', label: t('history.pnl.breakdown.columns.total_pnl') },
  { align: 'end', class: 'whitespace-nowrap w-px', key: 'inspect', label: t('history.pnl.breakdown.columns.inspect') },
]);

function categoryTitle(key: string): string {
  return isPnlEventCategory(key) ? t(CATEGORY_META[key].titleKey) : toHumanReadable(key, 'sentence');
}

function categoryDescription(key: string): string | undefined {
  return isPnlEventCategory(key) ? t(CATEGORY_META[key].descriptionKey) : undefined;
}

function inspectRoute(row: PnlBreakdownRow): RouteLocationRaw {
  return buildBreakdownInspectRoute({
    fromTimestamp,
    row,
    tab: get(activeTab),
    toTimestamp,
  });
}
</script>

<template>
  <section
    class="flex flex-col gap-3"
    data-testid="pnl-breakdown-section"
  >
    <TableFrame>
      <template #toolbar>
        <div class="flex flex-1 flex-wrap items-center justify-between gap-3">
          <h2 class="text-base font-semibold text-rui-text">
            {{ t('history.pnl.breakdown.title') }}
          </h2>
          <RuiTabs
            v-model="activeTab"
            variant="segmented"
            color="primary"
            data-testid="pnl-breakdown-tabs"
          >
            <RuiTab
              :value="PnlBreakdownTab.CATEGORY"
              data-testid="pnl-breakdown-tab-category"
            >
              {{ t('history.pnl.breakdown.tabs.by_category') }}
            </RuiTab>
            <RuiTab
              :value="PnlBreakdownTab.ASSET"
              data-testid="pnl-breakdown-tab-asset"
            >
              {{ t('history.pnl.breakdown.tabs.by_asset') }}
            </RuiTab>
            <RuiTab
              :value="PnlBreakdownTab.LOCATION"
              data-testid="pnl-breakdown-tab-location"
            >
              {{ t('history.pnl.breakdown.tabs.by_location') }}
            </RuiTab>
            <RuiTab
              :value="PnlBreakdownTab.MONTH"
              data-testid="pnl-breakdown-tab-month"
            >
              {{ t('history.pnl.breakdown.tabs.by_month') }}
            </RuiTab>
          </RuiTabs>
        </div>
      </template>

      <RuiDataTable
        :cols="cols"
        :rows="activeRows"
        :pagination="wholeTable"
        :global-items-per-page="false"
        row-attr="key"
        dense
        hide-pagination
        data-testid="pnl-breakdown-table"
      >
        <template #item.key="{ row }">
          <div class="flex flex-wrap items-center gap-2 min-w-0 py-0.5">
            <div
              v-if="activeTab === PnlBreakdownTab.CATEGORY"
              class="flex flex-col min-w-0"
            >
              <span class="text-sm font-medium text-rui-text truncate">
                {{ categoryTitle(row.key) }}
              </span>
              <span
                v-if="categoryDescription(row.key)"
                class="text-xs text-rui-text-secondary truncate"
              >
                {{ categoryDescription(row.key) }}
              </span>
            </div>

            <AssetDetails
              v-else-if="activeTab === PnlBreakdownTab.ASSET"
              :asset="row.key"
            />

            <LocationIcon
              v-else-if="activeTab === PnlBreakdownTab.LOCATION"
              :item="row.key"
              horizontal
              size="20px"
            />

            <div
              v-else
              class="flex flex-col min-w-0"
            >
              <span class="text-sm font-medium text-rui-text truncate">
                {{ formatMonthKey(row.key) }}
              </span>
              <span class="text-xs text-rui-text-secondary tabular-nums">
                {{ row.key }}
              </span>
            </div>

            <RuiChip
              v-if="row.numUnpricedEvents > 0"
              size="xs"
              variant="tonal"
              color="warning"
              class="shrink-0"
              data-testid="pnl-breakdown-unpriced-chip"
            >
              {{ t('history.pnl.breakdown.unpriced_count', { count: row.numUnpricedEvents }) }}
            </RuiChip>
          </div>
        </template>

        <template #item.numEvents="{ row }">
          <span class="tabular-nums text-rui-text">
            {{ row.numEvents }}
          </span>
        </template>

        <template #item.proceeds="{ row }">
          <FiatDisplay
            :value="row.proceeds"
            :currency="profitCurrency"
            class="tabular-nums"
          />
        </template>

        <template #item.basisRemoved="{ row }">
          <FiatDisplay
            :value="row.basisRemoved"
            :currency="profitCurrency"
            class="tabular-nums"
          />
        </template>

        <template #item.taxfreePnl="{ row }">
          <FiatDisplay
            :value="row.taxfreePnl"
            :currency="profitCurrency"
            pnl
            class="tabular-nums"
          />
        </template>

        <template #item.realizedPnl="{ row }">
          <FiatDisplay
            :value="row.realizedPnl"
            :currency="profitCurrency"
            pnl
            class="tabular-nums font-medium"
          />
        </template>

        <template #item.totalPnl="{ row }">
          <FiatDisplay
            :value="row.totalPnl"
            :currency="profitCurrency"
            pnl
            class="tabular-nums font-medium"
          />
        </template>

        <template #item.inspect="{ row }">
          <RouterLink
            :to="inspectRoute(row)"
            class="inline-flex items-center gap-1 text-xs font-medium text-rui-primary hover:underline whitespace-nowrap"
            data-testid="pnl-breakdown-inspect-link"
          >
            {{ t('history.pnl.breakdown.inspect_events') }}
            <RuiIcon
              name="lu-arrow-up-right"
              size="14"
            />
          </RouterLink>
        </template>

        <template #no-data>
          <div
            class="py-4 text-sm text-rui-text-secondary"
            data-testid="pnl-breakdown-empty"
          >
            {{ t('history.pnl.breakdown.empty') }}
          </div>
        </template>

        <template
          v-if="activeRows.length > 0"
          #tfoot
        >
          <tr
            class="sticky bottom-0 border-t border-rui-divider bg-rui-grey-50 dark:bg-white/[0.04] font-semibold"
            data-testid="pnl-breakdown-total-row"
          >
            <td class="text-rui-text">
              {{ t('history.pnl.breakdown.total') }}
            </td>
            <td
              class="text-right tabular-nums text-rui-text"
              data-testid="pnl-breakdown-total-events"
            >
              {{ totals.numEvents }}
            </td>
            <td
              class="text-right"
              data-testid="pnl-breakdown-total-proceeds"
            >
              <FiatDisplay
                :value="totals.proceeds"
                :currency="profitCurrency"
                class="tabular-nums"
              />
            </td>
            <td
              class="text-right"
              data-testid="pnl-breakdown-total-cost-basis"
            >
              <FiatDisplay
                :value="totals.basisRemoved"
                :currency="profitCurrency"
                class="tabular-nums"
              />
            </td>
            <td
              class="text-right"
              data-testid="pnl-breakdown-total-taxfree"
            >
              <FiatDisplay
                :value="totals.taxfreePnl"
                :currency="profitCurrency"
                pnl
                class="tabular-nums"
              />
            </td>
            <td
              class="text-right"
              data-testid="pnl-breakdown-total-taxable"
            >
              <FiatDisplay
                :value="totals.realizedPnl"
                :currency="profitCurrency"
                pnl
                class="tabular-nums font-medium"
              />
            </td>
            <td
              class="text-right"
              data-testid="pnl-breakdown-total-pnl"
            >
              <FiatDisplay
                :value="totals.totalPnl"
                :currency="profitCurrency"
                pnl
                class="tabular-nums font-medium"
              />
            </td>
            <td />
          </tr>
        </template>
      </RuiDataTable>
    </TableFrame>
  </section>
</template>
