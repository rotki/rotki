<script setup lang="ts">
import type { PriceIntent } from '@/modules/history/management/forms/price-intent';
import { toSentenceCase } from '@rotki/common';
import { RuiButton, RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { watchImmediate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import ToggleLocationLink from '@/modules/history/management/forms/common/ToggleLocationLink.vue';
import { useEventPriceConversion } from '@/modules/history/management/forms/use-event-price-conversion';
import AmountInput from '@/modules/shell/components/inputs/AmountInput.vue';
import AssetSelect from '@/modules/shell/components/inputs/AssetSelect.vue';
import TwoFieldsAmountInput from '@/modules/shell/components/inputs/TwoFieldsAmountInput.vue';

interface HistoryEventAssetPriceFormProps {
  timestamp: number;
  disableAsset?: boolean;
  /**
   * Errors for the two fields this form owns, already resolved to strings. Deliberately not a
   * validator instance: the parent owns validation, this component only renders what it is given.
   */
  errorMessages: {
    amount: string[];
    /** Omitted by forms whose asset is fixed (`disableAsset`), which have no asset rule at all. */
    asset?: string[];
  };
  noPriceFields?: boolean;
  hidePriceFields?: boolean;
  location: string | undefined;
  disabled?: boolean;
  type?: string;
}

const amount = defineModel<string>('amount', { required: true });
const asset = defineModel<string>('asset', { required: true });
/**
 * The price write this form would perform, reported up so the parent runs it as part of saving
 * rather than reaching back in through a template ref. `undefined` means there is nothing to write.
 */
const priceIntent = defineModel<PriceIntent | undefined>('priceIntent', { required: false });

const {
  timestamp,
  disableAsset,
  errorMessages,
  noPriceFields,
  hidePriceFields,
  location,
  disabled,
  type,
} = defineProps<HistoryEventAssetPriceFormProps>();

const emit = defineEmits<{
  blur: [source: 'amount' | 'asset'];
}>();

const { t } = useI18n({ useScope: 'global' });

const chain = ref<string>();
const showPriceFields = ref<boolean>(!hidePriceFields && !noPriceFields);

const {
  modelAssetToFiatPrice,
  currencySymbol,
  fetchedAssetToFiatPrice,
  fetching,
  modelFiatValue,
  modelFiatValueFocused,
} = useEventPriceConversion({
  amount,
  asset,
  showPriceFields,
  timestamp: () => timestamp,
});

/**
 * Only a price the user actually changed, for an asset that is not the display currency, is worth
 * writing.
 */
const pendingPriceIntent = computed<PriceIntent | undefined>(() => {
  if (noPriceFields || disabled)
    return undefined;

  const fromAsset = get(asset);
  const toAsset = get(currencySymbol);
  const price = get(modelAssetToFiatPrice);

  if (!fromAsset || fromAsset === toAsset || price === get(fetchedAssetToFiatPrice))
    return undefined;

  return { fromAsset, price, timestampMs: timestamp, toAsset };
});

watchImmediate(pendingPriceIntent, (intent) => {
  set(priceIntent, intent);
});
</script>

<template>
  <div>
    <div class="grid md:grid-cols-2 gap-4 mb-4">
      <AmountInput
        v-model="amount"
        sensitive
        :data-testid="type ? 'sub-event-amount' : 'amount'"
        :data-key="type"
        :disabled="disabled"
        :label="type ? t('transactions.events.form.asset_price.amount_label', { type: toSentenceCase((type)) }) : t('common.amount')"
        required
        :error-messages="errorMessages.amount"
        @blur="emit('blur', 'amount')"
      />
      <div class="relative min-w-0">
        <AssetSelect
          v-model="asset"
          :disabled="disabled || disableAsset"
          :data-testid="type ? 'sub-event-asset' : 'asset'"
          :data-key="type"
          :label="type ? t('transactions.events.form.asset_price.asset_label', { type: toSentenceCase((type)) }) : t('common.asset')"
          required
          :source="{ chain, showIgnored: true }"
          :error-messages="disableAsset ? [''] : errorMessages.asset ?? []"
          @blur="emit('blur', 'asset')"
        />
        <div class="absolute right-0 -top-1.5 flex items-center">
          <ToggleLocationLink
            v-model="chain"
            :disabled="disableAsset || disabled"
            :location="location"
          />
          <RuiTooltip
            v-if="hidePriceFields && !noPriceFields"
            :open-delay="400"
          >
            <template #activator>
              <RuiButton
                icon
                size="sm"
                variant="text"
                :aria-label="t('profit_loss_events.edit_historic_price')"
                @click="showPriceFields = !showPriceFields"
              >
                <RuiIcon
                  class="transition-all"
                  :class="{ '-rotate-180': showPriceFields }"
                  name="lu-chevron-down"
                  size="16"
                />
              </RuiButton>
            </template>
            {{ t('profit_loss_events.edit_historic_price') }}
          </RuiTooltip>
        </div>
      </div>
    </div>
    <TwoFieldsAmountInput
      v-if="showPriceFields && !noPriceFields"
      v-model:primary-value="modelAssetToFiatPrice"
      v-model:secondary-value="modelFiatValue"
      v-model:reversed="modelFiatValueFocused"
      sensitive
      class="mb-4"
      :loading="fetching"
      :disabled="fetching || disabled"
      :label="{
        primary: t('transactions.events.form.asset_price.label', {
          symbol: currencySymbol,
        }),
        secondary: t('common.value_in_symbol', {
          symbol: currencySymbol,
        }),
      }"
    />
  </div>
</template>
