<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import type { PnlAccount, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { type DataTableColumn, RuiChip, RuiDataTable, type TablePaginationData } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import { AssetAmountDisplay, FiatDisplay } from '@/modules/assets/amount-display/components';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import { buildCostBasisEventsRoute } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import PnlActionLink from '@/modules/history/pnl/components/PnlActionLink.vue';
import { useAccountMoneyColumns } from '@/modules/history/pnl/components/use-account-money-columns';

type AccountAsset = PnlAccount['assets'][number];

const { account, currency, filter } = defineProps<{
  account: PnlAccount;
  currency: string;
  filter?: PnlSummaryFilter;
}>();

const { t } = useI18n({ useScope: 'global' });
const pagination = ref<TablePaginationData>({ limit: 10, page: 1, total: account.assets.length });
const moneyColumns = useAccountMoneyColumns();
const cols = computed<DataTableColumn<AccountAsset>[]>(() => [
  { key: 'asset', label: t('common.asset') },
  { align: 'end', key: 'amountDisposed', label: t('history.pnl.cost_basis.amount_disposed') },
  ...get(moneyColumns),
  { align: 'end', key: 'actions', label: '' },
]);

/** History treats commas as separators between account labels. */
function historyLabel(row: AccountAsset): string | undefined {
  return row.eventLocationLabel?.includes(',') ? undefined : row.eventLocationLabel ?? undefined;
}

function eventsLabel(row: AccountAsset): string {
  if (!historyLabel(row))
    return t('history.pnl.cost_basis.view_location_events');
  return row.eventAsset ? t('history.pnl.cost_basis.view_events') : t('history.pnl.cost_basis.view_account_events');
}

function eventsRoute(row: AccountAsset): RouteLocationRaw {
  return buildCostBasisEventsRoute({
    ...filter,
    asset: row.eventAsset ?? filter?.asset,
    fromTimestamp: filter?.fromTimestamp,
    location: account.location,
    locationLabel: historyLabel(row),
    toTimestamp: filter?.toTimestamp,
  });
}
</script>

<template>
  <div
    class="p-3 bg-rui-grey-50 dark:bg-rui-grey-900"
    data-testid="pnl-account-assets"
  >
    <RuiDataTable
      v-model:pagination="pagination"
      :rows="account.assets"
      :cols="cols"
      :global-items-per-page="false"
      :hide-pagination="account.assets.length <= 10"
      row-attr="asset"
      dense
      outlined
    >
      <template #item.asset="{ row }">
        <div class="flex flex-wrap items-center gap-2">
          <AssetDetails :asset="row.asset" />
          <RuiChip
            v-if="row.unpriced"
            color="warning"
            size="xs"
            variant="tonal"
          >
            {{ t('history.pnl.cost_basis.unpriced') }}
          </RuiChip>
        </div>
      </template>
      <template #item.amountDisposed="{ row }">
        <AssetAmountDisplay
          :amount="row.amountDisposed"
          :asset="row.asset"
          no-collection-parent
        />
      </template>
      <template
        v-for="column in moneyColumns"
        :key="column.key"
        #[`item.${column.key}`]="{ row }"
      >
        <FiatDisplay
          :value="row[column.key]"
          :currency="currency"
          v-bind="column.display"
        />
      </template>
      <template #item.actions="{ row }">
        <PnlActionLink
          :to="eventsRoute(row)"
          data-testid="pnl-asset-events-link"
        >
          {{ eventsLabel(row) }}
        </PnlActionLink>
      </template>
    </RuiDataTable>
  </div>
</template>
