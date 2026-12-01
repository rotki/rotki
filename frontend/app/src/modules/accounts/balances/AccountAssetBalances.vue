<script setup lang="ts">
import type { AssetBalanceWithPrice, BigNumber } from '@rotki/common';
import type { AssetDisplay } from '@/modules/assets/types';
import { type DataTableColumn, type DataTableSortData, RuiCard, RuiDataTable } from '@rotki/ui-library';
import { computed, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay, ValueDisplay } from '@/modules/assets/amount-display/components';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import SpamLabel from '@/modules/assets/spam/SpamLabel.vue';
import { useAssetSpamEstimates } from '@/modules/assets/spam/use-asset-spam-estimate';
import BalanceTopProtocols from '@/modules/balances/protocols/BalanceTopProtocols.vue';
import { sum } from '@/modules/core/common/display/balances';
import { TableId, useRememberTableSorting } from '@/modules/core/table/use-remember-table-sorting';
import RowAppend from '@/modules/shell/components/RowAppend.vue';

interface AccountAssetBalancesProps {
  assets: AssetBalanceWithPrice[];
  title: string;
  flat?: boolean;
  selectionMode?: boolean;
}

const selected = defineModel<string[] | undefined>('selected', { required: true });

const { assets } = defineProps<AccountAssetBalancesProps>();

const sort = ref<DataTableSortData<AssetBalanceWithPrice>>({
  column: 'value',
  direction: 'desc' as const,
});

const { t } = useI18n({ useScope: 'global' });

const totalValue = computed<BigNumber>(() => sum(assets));

const { mark } = useAssetSpamEstimates(() => assets.map(({ asset }) => asset));

const ASSET_DISPLAY: AssetDisplay = { dense: true, inline: true, size: '24px' };

/** Keeps the shared display object for unmarked rows, so only a ringed row gets a fresh one. */
function assetDisplay(asset: string): AssetDisplay {
  const ring = mark(asset)?.ring;
  return ring ? { ...ASSET_DISPLAY, ring } : ASSET_DISPLAY;
}

const cols = computed<DataTableColumn<AssetBalanceWithPrice>[]>(() => [{
  cellClass: 'py-0.5',
  class: 'text-no-wrap w-full',
  key: 'asset',
  label: t('common.asset'),
  sortable: true,
}, {
  cellClass: 'py-0.5',
  class: 'text-no-wrap',
  key: 'perProtocol',
  label: t('common.location'),
  sortable: true,
}, {
  align: 'end',
  cellClass: 'py-0.5',
  class: 'text-no-wrap',
  key: 'price',
  label: t('common.price'),
  sortable: true,
}, {
  align: 'end',
  cellClass: 'py-0.5',
  class: 'text-no-wrap',
  key: 'amount',
  label: t('common.amount'),
  sortable: true,
}, {
  align: 'end',
  cellClass: 'py-0.5',
  class: 'text-no-wrap',
  key: 'value',
  label: t('common.value'),
  sortable: true,
}]);

useRememberTableSorting<AssetBalanceWithPrice>(TableId.ACCOUNT_ASSET_BALANCES, sort, cols);
</script>

<template>
  <RuiCard
    :no-padding="flat"
    :variant="flat ? 'flat' : 'outlined'"
    class="rounded-xl!"
  >
    <template
      v-if="!flat && title"
      #header
    >
      {{ title }}
    </template>
    <RuiDataTable
      v-model="selected"
      v-model:sort="sort"
      :rows="assets"
      :cols="cols"
      :empty="{ description: t('data_table.no_data') }"
      row-attr="asset"
      outlined
      dense
    >
      <template #item.asset="{ row }">
        <AssetDetails
          :asset="row.asset"
          :display="assetDisplay(row.asset)"
        >
          <template
            v-if="mark(row.asset)"
            #title-suffix
          >
            <SpamLabel
              :assessment="mark(row.asset)?.assessment"
              :marked="mark(row.asset)?.marked"
            />
          </template>
        </AssetDetails>
      </template>
      <template #item.perProtocol="{ row }">
        <BalanceTopProtocols
          v-if="row.perProtocol"
          :protocols="row.perProtocol"
          :loading="!row.price || row.price.lt(0)"
          :asset="row.asset"
        />
      </template>
      <template #item.price="{ row }">
        <FiatDisplay
          :value="row.price"
          :loading="!row.price || row.price.lt(0)"
          :price-asset="row.asset"
        />
      </template>
      <template #item.amount="{ row }">
        <ValueDisplay :value="row.amount" />
      </template>
      <template #item.value="{ row }">
        <FiatDisplay :value="row.value" />
      </template>
      <template #body.append>
        <RowAppend
          :label-colspan="selectionMode ? 5 : 4"
          :label="t('common.total')"
        >
          <FiatDisplay :value="totalValue" />
        </RowAppend>
      </template>
    </RuiDataTable>
  </RuiCard>
</template>
