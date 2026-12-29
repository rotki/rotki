<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlBreakdownRow, PnlBreakdowns, PnlSummaryFilter, PnlTotals } from '@/modules/history/pnl/types';
import { toHumanReadable } from '@rotki/common';
import {
  type DataTableColumn,
  type DataTableSortData,
  RuiChip,
  RuiDataTable,
  RuiMenuSelect,
  RuiTab,
  RuiTabs,
  type TablePaginationData,
} from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import { NO_COLLECTION_RESOLVE, useAssetInfoRetrieval } from '@/modules/assets/use-asset-info-retrieval';
import { useLocations } from '@/modules/core/common/use-locations';
import { onePage } from '@/modules/core/table/pagination-filter-utils';
import TableSearchField from '@/modules/core/table/TableSearchField.vue';
import {
  BREAKDOWN_PAGINATION_THRESHOLD,
  BREAKDOWN_TABS,
  type BreakdownTabConfig,
  buildBreakdownInspectRoute,
  buildCostBasisEventsRoute,
  CATEGORY_META,
  filterAssetBreakdownRows,
  formatMonthKey,
  isPnlEventCategory,
  MONEY_COLUMNS,
  PnlBreakdownTab,
} from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import PnlActionLink from '@/modules/history/pnl/components/PnlActionLink.vue';
import LocationIcon from '@/modules/shell/components/display/LocationIcon.vue';

interface DisplayBreakdownRow extends PnlBreakdownRow {
  sortLabel: string;
}

interface TabSelectOption {
  label: string;
  tab: PnlBreakdownTab;
}

const { breakdowns, disabled = false, filter, fromTimestamp, profitCurrency, totals, toTimestamp } = defineProps<{
  breakdowns: PnlBreakdowns;
  disabled?: boolean;
  profitCurrency: string;
  totals: PnlTotals;
  filter?: PnlSummaryFilter;
  fromTimestamp?: number;
  toTimestamp?: number;
}>();

const LABEL_COL_PADDING = 'px-2.5 2xl:px-4';
const DATA_COL_PADDING = 'px-2 2xl:px-3';

const { locale, t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();
const { getAssetInfo } = useAssetInfoRetrieval();
const { getLocationData } = useLocations();

const activeTab = ref<PnlBreakdownTab>(PnlBreakdownTab.CATEGORY);
const assetSearch = ref<string>('');
const sort = ref<DataTableSortData<DisplayBreakdownRow>>({ column: undefined, direction: 'asc' });
const pagination = ref<TablePaginationData>({
  limit: BREAKDOWN_PAGINATION_THRESHOLD,
  page: 1,
  total: 0,
});

const activeTabConfig = computed<BreakdownTabConfig>(() =>
  BREAKDOWN_TABS.find(entry => entry.tab === get(activeTab)) ?? BREAKDOWN_TABS[0]);

const activeRows = computed<readonly PnlBreakdownRow[]>(() => breakdowns[get(activeTabConfig).field]);

const isAssetSearchActive = computed<boolean>(() =>
  get(activeTab) === PnlBreakdownTab.ASSET && get(assetSearch).trim().length > 0);

const displayedRows = computed<readonly DisplayBreakdownRow[]>(() => {
  const rows = get(activeRows);
  const filtered = get(activeTab) === PnlBreakdownTab.ASSET
    ? filterAssetBreakdownRows(rows, get(assetSearch), (assetId) => {
        const info = getAssetInfo(assetId, NO_COLLECTION_RESOLVE);
        return info ? { name: info.name, symbol: info.symbol } : null;
      })
    : rows;

  return filtered.map(row => ({
    ...row,
    sortLabel: resolveSortLabel(row.key),
  }));
});

const hasRowLinks = computed<boolean>(() => get(activeTab) !== PnlBreakdownTab.CATEGORY);

const isPaginated = computed<boolean>(() => get(displayedRows).length > BREAKDOWN_PAGINATION_THRESHOLD);

const isPartialView = computed<boolean>(() => get(isAssetSearchActive) || get(isPaginated));

const tablePagination = computed<TablePaginationData>({
  get: () => (get(isPaginated) ? get(pagination) : onePage(get(displayedRows).length)),
  set: (value) => {
    if (get(isPaginated))
      set(pagination, value);
  },
});

const periodEventsRoute = computed<RouteLocationRaw>(() =>
  buildCostBasisEventsRoute({ ...filter, fromTimestamp, toTimestamp }));

const tabSelectOptions = computed<TabSelectOption[]>(() =>
  BREAKDOWN_TABS.map(entry => ({
    label: t(entry.tabLabelKey),
    tab: entry.tab,
  })));

const cols = computed<DataTableColumn<DisplayBreakdownRow>[]>(() => [
  {
    cellClass: LABEL_COL_PADDING,
    class: `${LABEL_COL_PADDING} min-w-36`,
    key: 'sortLabel',
    label: t(get(activeTabConfig).columnLabelKey),
    sortable: true,
  },
  {
    align: 'end',
    cellClass: `${DATA_COL_PADDING} whitespace-nowrap`,
    class: DATA_COL_PADDING,
    key: 'numEvents',
    label: t('common.events'),
    sortable: true,
  },
  ...MONEY_COLUMNS.map<DataTableColumn<DisplayBreakdownRow>>(column => ({
    align: 'end',
    cellClass: `${DATA_COL_PADDING} whitespace-nowrap`,
    class: DATA_COL_PADDING,
    key: column.rowKey,
    label: t(column.labelKey),
    sortable: true,
  })),
]);

function categoryTitle(key: string): string {
  return isPnlEventCategory(key) ? t(CATEGORY_META[key].titleKey) : toHumanReadable(key, 'sentence');
}

function monthLabel(rowKey: string): string {
  return formatMonthKey(rowKey, get(locale));
}

function resolveSortLabel(rowKey: string): string {
  switch (get(activeTab)) {
    case PnlBreakdownTab.ASSET:
      return getAssetInfo(rowKey, NO_COLLECTION_RESOLVE)?.symbol || rowKey;
    case PnlBreakdownTab.CATEGORY:
      return categoryTitle(rowKey);
    case PnlBreakdownTab.LOCATION:
      return getLocationData(rowKey)?.name || rowKey;
    case PnlBreakdownTab.MONTH:
      return rowKey;
  }
}

function inspectLabel(row: DisplayBreakdownRow): string {
  return t('history.pnl.breakdown.inspect_row_events', {
    count: formatCount(row.numEvents),
    label: get(activeTab) === PnlBreakdownTab.MONTH ? monthLabel(row.key) : row.sortLabel,
  }, row.numEvents);
}

function inspectRoute(rowKey: string): RouteLocationRaw {
  return buildBreakdownInspectRoute({
    ...filter,
    fromTimestamp,
    rowKey,
    tab: get(activeTab),
    toTimestamp,
  });
}

function resetPaginationPage(): void {
  set(pagination, { ...get(pagination), page: 1 });
}

watch(activeTab, () => {
  set(sort, { column: undefined, direction: 'asc' });
  set(assetSearch, '');
  resetPaginationPage();
});

watch(assetSearch, resetPaginationPage);
watch(() => breakdowns, resetPaginationPage);
</script>

<template>
  <section
    class="flex flex-col gap-3"
    data-testid="pnl-breakdown-section"
  >
    <RuiDataTable
      v-model:pagination="tablePagination"
      v-model:sort="sort"
      :cols="cols"
      :rows="displayedRows"
      :global-items-per-page="false"
      row-attr="key"
      dense
      outlined
      :hide-pagination="!isPaginated"
      data-testid="pnl-breakdown-table"
    >
      <template #toolbar>
        <div class="flex flex-1 min-w-0 flex-wrap items-center justify-between gap-3">
          <div class="flex flex-wrap items-center gap-3">
            <h2 class="text-base font-semibold text-rui-text">
              {{ t('history.pnl.breakdown.title') }}
            </h2>
            <PnlActionLink
              v-if="activeTab === PnlBreakdownTab.CATEGORY"
              :to="periodEventsRoute"
              :disabled="disabled"
              data-testid="pnl-breakdown-inspect-all-link"
            >
              {{ t('history.pnl.breakdown.inspect_all_events') }}
            </PnlActionLink>
          </div>
          <div class="flex w-full min-w-0 flex-wrap items-center gap-3 sm:w-auto sm:max-w-full">
            <span
              v-if="isAssetSearchActive"
              class="text-xs text-rui-text-secondary tabular-nums whitespace-nowrap"
              data-testid="pnl-breakdown-search-count"
            >
              {{ t('history.pnl.breakdown.showing_count', { shown: formatCount(displayedRows.length), total: formatCount(activeRows.length) }) }}
            </span>
            <TableSearchField
              v-if="activeTab === PnlBreakdownTab.ASSET"
              v-model="assetSearch"
              data-testid="pnl-breakdown-asset-search"
            />
            <div class="w-full sm:hidden">
              <RuiMenuSelect
                v-model="activeTab"
                :options="tabSelectOptions"
                key-attr="tab"
                text-attr="label"
                dense
                details="hidden"
                :label="t('history.pnl.breakdown.group_by')"
                data-testid="pnl-breakdown-tab-select"
              />
            </div>
            <div class="hidden max-w-full sm:block">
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
          </div>
        </div>
      </template>
      <template #item.sortLabel="{ row }">
        <div
          class="flex flex-wrap items-center gap-2 min-w-0 py-0.5"
          :class="{ 'max-w-38 2xl:max-w-none': activeTab === PnlBreakdownTab.ASSET }"
        >
          <div
            v-if="activeTab === PnlBreakdownTab.CATEGORY"
            class="flex flex-col min-w-0"
          >
            <span class="text-sm font-medium text-rui-text">
              {{ categoryTitle(row.key) }}
            </span>
            <span
              v-if="isPnlEventCategory(row.key)"
              class="text-xs text-rui-text-secondary"
            >
              {{ t(CATEGORY_META[row.key].descriptionKey) }}
            </span>
          </div>

          <AssetDetails
            v-else-if="activeTab === PnlBreakdownTab.ASSET"
            :asset="row.key"
            class="min-w-0 max-w-full"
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
            <span class="text-sm font-medium text-rui-text">
              {{ monthLabel(row.key) }}
            </span>
            <span
              v-if="monthLabel(row.key) !== row.key"
              class="text-xs text-rui-text-secondary tabular-nums"
              data-testid="pnl-breakdown-month-raw-key"
            >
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
            {{ t('history.pnl.kpi.unpriced_count', { count: formatCount(row.numUnpricedEvents) }) }}
          </RuiChip>
        </div>
      </template>

      <template #item.numEvents="{ row }">
        <PnlActionLink
          v-if="hasRowLinks"
          :to="inspectRoute(row.key)"
          :disabled="disabled"
          size="sm"
          class="tabular-nums"
          :aria-label="inspectLabel(row)"
          data-testid="pnl-breakdown-inspect-link"
        >
          {{ formatCount(row.numEvents) }}
        </PnlActionLink>
        <span
          v-else
          class="tabular-nums text-rui-text"
        >
          {{ formatCount(row.numEvents) }}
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

      <template #no-data>
        <div
          class="py-4 text-sm text-rui-text-secondary"
          data-testid="pnl-breakdown-empty"
        >
          {{ isAssetSearchActive ? t('history.pnl.breakdown.empty_search') : t('history.pnl.breakdown.empty') }}
        </div>
      </template>

      <template
        v-if="displayedRows.length > 0"
        #tfoot
      >
        <tr
          class="sticky bottom-0 border-t border-rui-divider bg-rui-grey-50 dark:bg-rui-grey-900 font-semibold"
          data-testid="pnl-breakdown-total-row"
        >
          <td
            class="text-rui-text"
            :class="LABEL_COL_PADDING"
            data-testid="pnl-breakdown-total-label"
          >
            {{ isPartialView ? t('history.pnl.breakdown.period_total') : t('common.total') }}
          </td>
          <td
            class="text-right tabular-nums whitespace-nowrap text-rui-text"
            :class="DATA_COL_PADDING"
            data-testid="pnl-breakdown-total-events"
          >
            <PnlActionLink
              v-if="hasRowLinks"
              :to="periodEventsRoute"
              :disabled="disabled"
              size="sm"
              :aria-label="t('history.pnl.breakdown.inspect_all_events')"
              data-testid="pnl-breakdown-total-link"
            >
              {{ formatCount(totals.numEvents) }}
            </PnlActionLink>
            <template v-else>
              {{ formatCount(totals.numEvents) }}
            </template>
          </td>
          <td
            v-for="column in MONEY_COLUMNS"
            :key="column.rowKey"
            class="text-right whitespace-nowrap"
            :class="DATA_COL_PADDING"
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
        </tr>
      </template>
    </RuiDataTable>
  </section>
</template>
