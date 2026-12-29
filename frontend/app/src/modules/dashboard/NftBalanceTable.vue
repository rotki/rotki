<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import { RuiButton, RuiDataTable, RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, type HTMLAttributes, onMounted, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { AssetAmountDisplay, FiatDisplay } from '@/modules/assets/amount-display/components';
import { canRetryNftMetadata } from '@/modules/assets/nfts';
import NftDetails from '@/modules/balances/nft/NftDetails.vue';
import NftMetadataRetry from '@/modules/balances/nft/NftMetadataRetry.vue';
import { useNftData } from '@/modules/balances/non-fungible/use-nft-data';
import { useTableEmptyState } from '@/modules/core/table/use-table-empty-state';
import DashboardExpandableTable from '@/modules/dashboard/DashboardExpandableTable.vue';
import VisibleColumnsSelector from '@/modules/dashboard/VisibleColumnsSelector.vue';
import { fitsEveryLimit } from '@/modules/session/use-items-per-page';
import { DashboardTableType } from '@/modules/settings/types/frontend-settings';
import PercentageDisplay from '@/modules/shell/components/display/PercentageDisplay.vue';
import RowAppend from '@/modules/shell/components/RowAppend.vue';

/**
 * Attributes are forwarded explicitly in the template below, since with no nfts this section renders
 * a comment root, which vue cannot inherit onto and warns about.
 */
defineOptions({ inheritAttrs: false });

defineProps<
  /* @vue-ignore */ HTMLAttributes
>();

const nonFungibleRoute: RouteLocationRaw = { name: '/balances/non-fungible/' };
const group = DashboardTableType.NFT;

const { t } = useI18n({ useScope: 'global' });

const {
  cols,
  currencySymbol,
  data,
  dataLoading,
  error,
  fetchData,
  found,
  percentageOfCurrentGroup,
  percentageOfTotalNetValue,
  refreshNonFungibleBalances,
  sectionLoading,
  sort,
  pagination,
  totalValue,
} = useNftData({ dashboard: true });

const emptyState = useTableEmptyState({ error });

onMounted(async () => {
  await fetchData();
  await refreshNonFungibleBalances();
});

/**
 * The section is only worth showing once we know there is at least one nft. `found` starts at zero and the fetch
 * happens on mount, so this also keeps an empty table from flashing before the first response arrives.
 */
const hasBalances = computed<boolean>(() => get(found) > 0);

const hidePagination = computed<boolean>(() => fitsEveryLimit(get(found)));

watch(sectionLoading, async (isLoading, wasLoading) => {
  if (!isLoading && wasLoading)
    await fetchData();
});
</script>

<template>
  <DashboardExpandableTable
    v-if="hasBalances"
    v-bind="$attrs"
    :count="found"
  >
    <template #title>
      {{ t('nft_balance_table.title') }}
    </template>
    <template #titleActions>
      <RouterLink :to="nonFungibleRoute">
        <RuiButton
          variant="text"
          icon
          size="sm"
          :aria-label="t('nft_balance_table.open_page')"
        >
          <RuiIcon
            name="lu-chevron-right"
            size="18"
          />
        </RuiButton>
      </RouterLink>
    </template>
    <template #details>
      <VisibleColumnsSelector
        :group="group"
        size="sm"
      />
    </template>
    <template #shortDetails>
      <FiatDisplay
        v-if="totalValue"
        :value="totalValue"
        class="text-h6 font-bold"
      />
    </template>

    <RuiDataTable
      v-model:sort.external="sort"
      v-model:pagination.external="pagination"
      :cols="cols"
      :rows="data"
      :loading="dataLoading"
      :empty="emptyState"
      row-attr="id"
      sticky-header
      dense
      :hide-pagination="hidePagination"
      class="rounded-t-none!"
      :class="{ 'border-t border-default': !hidePagination }"
    >
      <template #item.name="{ row }">
        <div class="flex items-center gap-2">
          <NftDetails
            class="min-w-0"
            :identifier="row.id"
            :amount="row.amount"
            size="32px"
          />
          <NftMetadataRetry
            v-if="canRetryNftMetadata(row.metadataStatus)"
            :key="row.id"
            :identifier="row.id"
            compact
            @updated="fetchData()"
          />
          <RouterLink
            v-else-if="row.metadataStatus === 'blocked'"
            :to="{ name: '/nfts/', query: { collection: row.id.split('_')[2] } }"
            class="text-caption text-rui-primary underline"
            data-testid="nft-metadata-blocked"
          >
            {{ t('nft_balance_table.metadata_blocked') }}
          </RouterLink>
        </div>
      </template>
      <template #item.priceInAsset="{ row }">
        <AssetAmountDisplay
          v-if="row.priceAsset !== currencySymbol"
          :amount="row.priceInAsset"
          :asset="row.priceAsset"
        />
        <span v-else>-</span>
      </template>
      <template #item.price="{ row }">
        <FiatDisplay
          :value="row.price"
          no-scramble
        />
      </template>
      <template #item.percentageOfTotalNetValue="{ row }">
        <PercentageDisplay
          :value="percentageOfTotalNetValue(row.price.multipliedBy(row.amount))"
          :asset-padding="0.1"
        />
      </template>
      <template #item.percentageOfTotalCurrentGroup="{ row }">
        <PercentageDisplay
          :value="percentageOfCurrentGroup(row.price.multipliedBy(row.amount))"
          :asset-padding="0.1"
        />
      </template>
      <template #body.append>
        <RowAppend
          label-colspan="2"
          :label="t('common.total')"
          :right-patch-colspan="cols.length - 3"
          :is-mobile="false"
          variant="bordered"
        >
          <FiatDisplay
            v-if="totalValue"
            :value="totalValue"
            class="font-bold"
          />
        </RowAppend>
      </template>
    </RuiDataTable>
  </DashboardExpandableTable>
</template>
