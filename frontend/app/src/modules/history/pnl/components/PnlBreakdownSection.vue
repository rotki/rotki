<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlBreakdownRow, PnlBreakdowns, PnlTotals } from '@/modules/history/pnl/types';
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
import { onePage } from '@/modules/core/table/pagination-filter-utils';
import TableFrame from '@/modules/core/table/TableFrame.vue';
import {
  BREAKDOWN_TABS,
  type BreakdownTabConfig,
  buildBreakdownInspectRoute,
  CATEGORY_META,
  formatMonthKey,
  isPnlEventCategory,
  MONEY_COLUMNS,
  PnlBreakdownTab,
} from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import LocationIcon from '@/modules/shell/components/display/LocationIcon.vue';

const { breakdowns, fromTimestamp, profitCurrency, totals, toTimestamp } = defineProps<{
  breakdowns: PnlBreakdowns;
  profitCurrency: string;
  totals: PnlTotals;
  fromTimestamp?: number;
  toTimestamp?: number;
}>();

const { t } = useI18n({ useScope: 'global' });

const activeTab = ref<PnlBreakdownTab>(PnlBreakdownTab.CATEGORY);

const activeTabConfig = computed<BreakdownTabConfig>(() =>
  BREAKDOWN_TABS.find(entry => entry.tab === get(activeTab)) ?? BREAKDOWN_TABS[0]);

const activeRows = computed<readonly PnlBreakdownRow[]>(() => breakdowns[get(activeTabConfig).field]);

const wholeTable = computed<TablePaginationData>(() => onePage(get(activeRows).length));

const cols = computed<DataTableColumn<PnlBreakdownRow>[]>(() => [
  { class: 'min-w-48', key: 'key', label: t(get(activeTabConfig).columnLabelKey) },
  { align: 'end', class: 'whitespace-nowrap', key: 'numEvents', label: t('common.events') },
  ...MONEY_COLUMNS.map<DataTableColumn<PnlBreakdownRow>>(column => ({
    align: 'end',
    class: 'whitespace-nowrap',
    key: column.rowKey,
    label: t(column.labelKey),
  })),
  { align: 'end', class: 'whitespace-nowrap w-px', key: 'inspect', label: t('history.pnl.breakdown.columns.inspect') },
]);

function categoryTitle(key: string): string {
  return isPnlEventCategory(key) ? t(CATEGORY_META[key].titleKey) : toHumanReadable(key, 'sentence');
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
              v-for="entry in BREAKDOWN_TABS"
              :key="entry.tab"
              :value="entry.tab"
              :data-testid="entry.testId"
            >
              {{ t(entry.tabLabelKey) }}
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
                v-if="isPnlEventCategory(row.key)"
                class="text-xs text-rui-text-secondary truncate"
              >
                {{ t(CATEGORY_META[row.key].descriptionKey) }}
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
              {{ t('history.pnl.kpi.unpriced_count', { count: row.numUnpricedEvents }) }}
            </RuiChip>
          </div>
        </template>

        <template #item.numEvents="{ row }">
          <span class="tabular-nums text-rui-text">
            {{ row.numEvents }}
          </span>
        </template>

        <template
          v-for="column in MONEY_COLUMNS"
          :key="column.rowKey"
          #[`item.${column.rowKey}`]="{ row }"
        >
          <FiatDisplay
            :value="row[column.rowKey]"
            :currency="profitCurrency"
            :pnl="column.pnl"
            class="tabular-nums"
            :class="{ 'font-medium': column.bold }"
          />
        </template>

        <template #item.inspect="{ row }">
          <RouterLink
            :to="inspectRoute(row)"
            class="inline-flex items-center gap-1 text-xs font-medium text-rui-primary hover:underline whitespace-nowrap"
            data-testid="pnl-breakdown-inspect-link"
          >
            {{ t('common.events') }}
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
            class="sticky bottom-0 border-t border-rui-divider bg-rui-grey-50 dark:bg-rui-grey-900 font-semibold"
            data-testid="pnl-breakdown-total-row"
          >
            <td class="text-rui-text">
              {{ t('common.total') }}
            </td>
            <td
              class="text-right tabular-nums text-rui-text"
              data-testid="pnl-breakdown-total-events"
            >
              {{ totals.numEvents }}
            </td>
            <td
              v-for="column in MONEY_COLUMNS"
              :key="column.rowKey"
              class="text-right"
              :data-testid="column.footerTestId"
            >
              <FiatDisplay
                :value="totals[column.totalKey]"
                :currency="profitCurrency"
                :pnl="column.pnl"
                class="tabular-nums"
                :class="{ 'font-medium': column.bold }"
              />
            </td>
            <td />
          </tr>
        </template>
      </RuiDataTable>
    </TableFrame>
  </section>
</template>
