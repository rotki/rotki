<script setup lang="ts">
import type { EditableMissingPrice, MissingPrice } from '@/modules/reports/report-types';
import { type DataTableColumn, type DataTableSortData, RuiButton, RuiDataTable, RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { computed, onMounted, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import { useRouter } from 'vue-router';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import { useEditableMissingPrices } from '@/modules/assets/prices/use-editable-missing-prices';
import { useAssetInfoRetrieval } from '@/modules/assets/use-asset-info-retrieval';
import ScrollableDialogContent from '@/modules/core/table/ScrollableDialogContent.vue';
import { TableId, useRememberTableSorting } from '@/modules/core/table/use-remember-table-sorting';
import { HistoryEventFilterKeys } from '@/modules/history/events/history-event-filter-keys';
import MissingPriceRefreshButton from '@/modules/reports/MissingPriceRefreshButton.vue';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';
import AmountInput from '@/modules/shell/components/inputs/AmountInput.vue';

const { items, isPinned } = defineProps<{
  items: MissingPrice[];
  isPinned: boolean;
}>();

const emit = defineEmits<{
  pin: [];
}>();

defineSlots<{
  actions: (props: { items: EditableMissingPrice[] }) => any;
}>();

const { t } = useI18n({ useScope: 'global' });
const router = useRouter();

const sort = ref<DataTableSortData<EditableMissingPrice>>([]);

const { getAssetField } = useAssetInfoRetrieval();

const {
  clearError,
  errorMessages,
  formattedItems,
  getHistoricalPrices,
  refreshHistoricalPrice,
  refreshing,
  updatePrice,
} = useEditableMissingPrices({
  items: () => items,
  keyOf: createKey,
});

function createKey(item: MissingPrice): string {
  return item.fromAsset + item.toAsset + item.time;
}

const headers = computed<DataTableColumn<EditableMissingPrice>[]>(() => {
  const pinned = isPinned;
  return [
    {
      key: 'fromAsset',
      label: pinned ? t('common.asset') : t('profit_loss_report.actionable.missing_prices.headers.from_asset'),
      sortable: true,
    },
    ...(!pinned
      ? [
          {
            cellClass: pinned ? 'px-2' : '',
            key: 'toAsset',
            label: t('profit_loss_report.actionable.missing_prices.headers.to_asset'),
            sortable: true,
          },
          {
            key: 'time',
            label: t('common.datetime'),
            sortable: true,
          },
        ]
      : []),
    {
      align: 'end',
      cellClass: 'py-2',
      class: 'w-60',
      key: 'price',
      label: t('common.price'),
    },
    {
      align: 'end',
      cellClass: 'px-2',
      class: 'w-0',
      key: 'actions',
      label: '',
    },
  ];
});

useRememberTableSorting<EditableMissingPrice>(TableId.REPORTS_MISSING_PRICES, sort, headers);

/**
 * Opens the history events of the second the price is missing at.
 *
 * @remarks
 * Not narrowed to the asset: the missing price can be of an asset the event does not carry, such as
 * the underlying of a token, and filtering by it would then hide the event.
 */
async function showInHistoryEvents({ time }: MissingPrice): Promise<void> {
  emit('pin');

  await router.push({
    name: '/history/events/',
    query: {
      [HistoryEventFilterKeys.END]: time.toString(),
      [HistoryEventFilterKeys.START]: time.toString(),
      inclusiveEndSecond: 'true',
    },
  });
}

onMounted(async () => {
  await getHistoricalPrices();
});
</script>

<template>
  <ScrollableDialogContent fill>
    <RuiDataTable
      v-model:sort="sort"
      :cols="headers"
      :rows="formattedItems"
      :dense="isPinned"
      row-attr="fromAsset"
      sticky-header
    >
      <template #item.fromAsset="{ row }">
        <template v-if="isPinned">
          <AssetDetails
            :asset="row.fromAsset"
            class="max-w-44!"
          />
          <div class="flex flex-wrap items-center gap-x-1.5 text-xs text-rui-text-secondary">
            <RuiIcon
              name="lu-arrow-right"
              size="12"
            />
            <span class="font-medium text-rui-text">{{ getAssetField(row.toAsset, 'symbol') || row.toAsset }}</span>
            <span
              aria-hidden="true"
              class="size-0.5 rounded-full bg-current"
            />
            <DateDisplay
              class="whitespace-nowrap"
              :timestamp="row.time"
            />
          </div>
        </template>
        <AssetDetails
          v-else
          :asset="row.fromAsset"
        />
      </template>
      <template #item.toAsset="{ row }">
        <AssetDetails
          :asset="row.toAsset"
          :display="{ inline: true, size: '20px' }"
        />
      </template>
      <template #item.time="{ row }">
        <DateDisplay
          class="whitespace-nowrap"
          :timestamp="row.time"
        />
      </template>
      <template #item.price="{ row }">
        <AmountInput
          v-model="row.price"
          class="text-left min-w-30"
          dense
          :disabled="row.useRefreshedHistoricalPrice"
          :label="t('profit_loss_report.actionable.missing_prices.input_price')"
          label-placement="hidden"
          :placeholder="t('profit_loss_report.actionable.missing_prices.input_price')"
          details="auto"
          :success-messages="row.saved ? [t('profit_loss_report.actionable.missing_prices.price_is_saved')] : []"
          :error-messages="errorMessages[createKey(row)]"
          data-testid="missing-price-input"
          @focus="clearError(row)"
          @update:model-value="clearError(row)"
          @blur="updatePrice(row)"
        >
          <template #append>
            <MissingPriceRefreshButton
              v-if="row.rateLimited"
              :disabled="!!row.price || refreshing"
              :loading="refreshing"
              @refresh="refreshHistoricalPrice(row)"
            />
          </template>
        </AmountInput>
      </template>
      <template #item.actions="{ row }">
        <RuiTooltip :open-delay="400">
          <template #activator>
            <RuiButton
              variant="text"
              color="primary"
              icon
              size="sm"
              :aria-label="t('profit_loss_report.actionable.missing_acquisitions.show_in_history_event')"
              data-testid="missing-price-show-event"
              @click="showInHistoryEvents(row)"
            >
              <RuiIcon
                name="lu-chevron-right"
                size="18"
              />
            </RuiButton>
          </template>
          {{ t('profit_loss_report.actionable.missing_acquisitions.show_in_history_event') }}
        </RuiTooltip>
      </template>
    </RuiDataTable>
    <template #footer>
      <slot
        name="actions"
        :items="formattedItems"
      />
    </template>
  </ScrollableDialogContent>
</template>
