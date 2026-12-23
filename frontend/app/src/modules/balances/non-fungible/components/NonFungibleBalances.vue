<script setup lang="ts">
import { RuiDataTable, RuiSwitch } from '@rotki/ui-library';
import { onMounted, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import NonFungibleBalancesFilter from '@/modules/accounts/balances/NonFungibleBalancesFilter.vue';
import { AssetAmountDisplay, FiatDisplay } from '@/modules/assets/amount-display/components';
import LatestPriceFormDialog from '@/modules/assets/prices/latest/LatestPriceFormDialog.vue';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import NftDetails from '@/modules/balances/nft/NftDetails.vue';
import NftPriceSourceLabel from '@/modules/balances/nft/NftPriceSourceLabel.vue';
import { useTableEmptyState } from '@/modules/core/table/use-table-empty-state';
import SuccessDisplay from '@/modules/shell/components/display/SuccessDisplay.vue';
import RowActions from '@/modules/shell/components/RowActions.vue';
import RowAppend from '@/modules/shell/components/RowAppend.vue';
import TablePageLayout from '@/modules/shell/layout/TablePageLayout.vue';
import { useNftAssetIgnoring } from '../use-nft-asset-ignoring';
import { useNftData } from '../use-nft-data';
import { useNftPriceManagement } from '../use-nft-price-management';
import NonFungibleBalancesActions from './NonFungibleBalancesActions.vue';
import NonFungibleBalancesEmptyNotice from './NonFungibleBalancesEmptyNotice.vue';

const { t } = useI18n({ useScope: 'global' });
const { useIsAssetIgnored } = useAssetsStore();

const {
  cols,
  currencySymbol,
  data,
  dataLoading,
  error,
  fetchData,
  modelIgnoredAssetsHandling,
  pagination,
  refreshNonFungibleBalances,
  sectionLoading,
  sort,
  totalValue,
} = useNftData();

const emptyState = useTableEmptyState({ error });

const selectionMode = ref<boolean>(false);

const {
  customPrice,
  deleteConfirm,
  deletePrice,
  hasCustomPrice,
  modelOpenPriceDialog,
  setPriceForm,
} = useNftPriceManagement(fetchData);

const {
  massIgnore,
  modelSelected,
  toggleIgnoreAsset,
} = useNftAssetIgnoring(fetchData, modelIgnoredAssetsHandling);

onMounted(async () => {
  await fetchData();
  await refreshNonFungibleBalances();
});

watch(sectionLoading, async (isLoading, wasLoading) => {
  if (!isLoading && wasLoading)
    await fetchData();
});
</script>

<template>
  <TablePageLayout :title="[t('navigation_menu.balances'), t('navigation_menu.balances_sub.non_fungible_balances')]">
    <template #buttons>
      <NonFungibleBalancesActions
        :section-loading="sectionLoading"
        @refresh="refreshNonFungibleBalances(true)"
      />
    </template>

    <RuiDataTable
      v-model:sort.external="sort"
      v-model:pagination.external="pagination"
      :model-value="selectionMode ? modelSelected : undefined"
      row-attr="id"
      dense
      outlined
      class="bg-rui-surface"
      :cols="cols"
      :empty="emptyState"
      :rows="data"
      :loading="dataLoading"
      data-testid="nft-balances"
      @update:model-value="modelSelected = $event ?? []"
    >
      <template #toolbar>
        <NonFungibleBalancesFilter
          v-model:selected="modelSelected"
          v-model:ignored-assets-handling="modelIgnoredAssetsHandling"
          v-model:selection-mode="selectionMode"
          @mass-ignore="massIgnore($event)"
        />
      </template>
      <template #item.name="{ row }">
        <NftDetails
          :identifier="row.id"
          :amount="row.amount"
        />
      </template>
      <template #item.ignored="{ row }">
        <div class="flex justify-center">
          <RuiSwitch
            color="primary"
            details="hidden"
            :model-value="useIsAssetIgnored(row.id).value"
            @update:model-value="toggleIgnoreAsset(row)"
          />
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
        <div class="flex flex-col items-end">
          <FiatDisplay
            :value="row.price"
            no-scramble
          />
          <NftPriceSourceLabel
            v-if="row.priceSource"
            :source="row.priceSource"
          />
        </div>
      </template>
      <template #item.actions="{ row }">
        <RowActions
          :delete-tooltip="t('assets.custom_price.delete.tooltip')"
          :edit-tooltip="t('assets.custom_price.edit.tooltip')"
          :delete-disabled="!row.manuallyInput"
          :delete-confirm="deleteConfirm(row)"
          @delete-click="deletePrice(row)"
          @edit-click="setPriceForm(row)"
        />
      </template>
      <template #item.manuallyInput="{ row }">
        <SuccessDisplay
          v-if="row.manuallyInput"
          class="mx-auto"
          success
        />
        <div v-else />
      </template>
      <template
        v-if="data.length > 0"
        #body.append
      >
        <RowAppend
          v-if="totalValue"
          :label-colspan="selectionMode ? 4 : 3"
          :label="t('common.total')"
          :right-patch-colspan="2"
        >
          <FiatDisplay
            class="font-bold"
            :value="totalValue"
          />
        </RowAppend>
      </template>
      <template
        v-if="!error"
        #no-data
      >
        <NonFungibleBalancesEmptyNotice v-model:ignored-assets-handling="modelIgnoredAssetsHandling" />
      </template>
    </RuiDataTable>

    <LatestPriceFormDialog
      v-model:open="modelOpenPriceDialog"
      :editable-item="hasCustomPrice ? customPrice : null"
      :prefill="hasCustomPrice ? null : customPrice"
      disable-from-asset
      @refresh="fetchData()"
    />
  </TablePageLayout>
</template>
