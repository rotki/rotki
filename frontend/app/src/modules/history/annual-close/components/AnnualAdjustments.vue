<script setup lang="ts">
import { RuiButton, RuiIcon, RuiMenuSelect, RuiTextField } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import AssetSelect from '@/modules/shell/components/inputs/AssetSelect.vue';
import { type AnnualFormState, closingTimestamp, rowKey, type TreatmentOption, utcDateTime } from '../annual-form';
import AnnualCsvInput from './AnnualCsvInput.vue';

const mappings = defineModel<AnnualFormState['mappings']>('mappings', { required: true });
const prices = defineModel<AnnualFormState['prices']>('prices', { required: true });
const overrides = defineModel<AnnualFormState['overrides']>('overrides', { required: true });

const pricesCsv = defineModel<string>('pricesCsv', { required: true });
const mappingsCsv = defineModel<string>('mappingsCsv', { required: true });
const overridesCsv = defineModel<string>('overridesCsv', { required: true });
const pendingOverrides = defineModel<boolean>('pendingOverrides', { required: true });
const pendingPrices = defineModel<boolean>('pendingPrices', { required: true });
const pendingMappings = defineModel<boolean>('pendingMappings', { required: true });

const { errors, treatments, year } = defineProps<{
  errors: (path: string) => string[];
  treatments: TreatmentOption[];
  year: string;
}>();

const { t } = useI18n({ useScope: 'global' });

const overrideTreatments = computed<{ label: string; value: NonNullable<AnnualFormState['overrides'][number]['treatment']> }[]>(() => [
  ...treatments,
  { label: t('history.annual_close.treatment.receipt_units'), value: 'receipt_units' },
]);

const showReceiptGuide = computed<boolean>(() => get(overrides).some(row => row.treatment === 'receipt_units')
  || get(overridesCsv).includes('receipt_units'));

const showImports = computed<boolean>(() =>
  !!get(pricesCsv) || !!get(mappingsCsv) || !!get(overridesCsv)
  || ['pricesCsv', 'mappingsCsv', 'overridesCsv'].some(name => errors(name).length > 0),
);

function addPrice(): void {
  const timestamp = /^\d{4}$/.test(year) ? utcDateTime(closingTimestamp(Number(year))) : '';
  get(prices).push({ asset: '', price: '', reason: '', timestamp });
}
</script>

<template>
  <div class="flex flex-col gap-4">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h3 class="text-subtitle-1 font-medium">
        {{ t('history.annual_close.adjustments') }}
      </h3>
      <div class="flex flex-wrap gap-2">
        <RuiButton
          size="sm"
          variant="outlined"
          data-testid="annual-add-mapping"
          @click="mappings.push({ asset: '', pool: '' })"
        >
          {{ t('history.annual_close.add_mapping') }}
        </RuiButton>
        <RuiButton
          size="sm"
          variant="outlined"
          data-testid="annual-add-price"
          @click="addPrice()"
        >
          {{ t('history.annual_close.add_price') }}
        </RuiButton>
        <RuiButton
          size="sm"
          variant="outlined"
          data-testid="annual-add-override"
          @click="overrides.push({ reason: '', ref: '' })"
        >
          {{ t('history.annual_close.add_override') }}
        </RuiButton>
      </div>
    </div>

    <p
      v-if="mappings.length > 0"
      class="text-body-2 text-rui-text-secondary"
    >
      {{ t('history.annual_close.mapping_hint') }}
    </p>
    <div
      v-for="(row, index) in mappings"
      :key="rowKey(row)"
      class="flex items-start gap-2"
    >
      <div class="grid min-w-0 flex-1 gap-3 md:grid-cols-2">
        <RuiTextField
          v-model.trim="row.asset"
          :label="t('history.annual_close.source_asset')"
          :error-messages="errors(`mappings.${index}.asset`)"
          data-testid="annual-mapping-asset"
          dense
        />
        <AssetSelect
          v-model="row.pool"
          :label="t('history.annual_close.pool')"
          :error-messages="errors(`mappings.${index}.pool`)"
          data-testid="annual-mapping-pool"
          dense
        />
      </div>
      <RuiButton
        class="mt-6"
        icon
        variant="text"
        :aria-label="t('history.annual_close.remove_mapping', { number: index + 1 })"
        data-testid="annual-remove-mapping"
        @click="mappings.splice(index, 1)"
      >
        <RuiIcon name="lu-trash-2" />
      </RuiButton>
    </div>

    <p
      v-if="prices.length > 0"
      class="text-body-2 text-rui-text-secondary"
    >
      {{ t('history.annual_close.price_hint') }}
    </p>
    <div
      v-for="(row, index) in prices"
      :key="rowKey(row)"
      class="flex items-start gap-2"
    >
      <div class="grid min-w-0 flex-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
        <RuiTextField
          v-model.trim="row.asset"
          :label="t('history.annual_close.asset_id')"
          :error-messages="errors(`prices.${index}.asset`)"
          data-testid="annual-price-asset"
          dense
        />
        <RuiTextField
          v-model="row.timestamp"
          type="datetime-local"
          step="1"
          :label="t('history.annual_close.timestamp')"
          :error-messages="errors(`prices.${index}.timestamp`)"
          data-testid="annual-price-date"
          dense
        />
        <RuiTextField
          v-model.trim="row.price"
          inputmode="decimal"
          :label="t('history.annual_close.price')"
          :error-messages="errors(`prices.${index}.price`)"
          data-testid="annual-price-value"
          dense
        />
        <RuiTextField
          v-model="row.reason"
          :label="t('history.annual_close.reason')"
          :error-messages="errors(`prices.${index}.reason`)"
          data-testid="annual-price-reason"
          dense
        />
      </div>
      <RuiButton
        class="mt-6"
        icon
        variant="text"
        :aria-label="t('history.annual_close.remove_price', { number: index + 1 })"
        data-testid="annual-remove-price"
        @click="prices.splice(index, 1)"
      >
        <RuiIcon name="lu-trash-2" />
      </RuiButton>
    </div>

    <p
      v-if="overrides.length > 0"
      class="text-body-2 text-rui-text-secondary"
    >
      {{ t('history.annual_close.override_hint') }}
    </p>
    <div
      v-if="showReceiptGuide"
      class="flex flex-col gap-1 text-body-2 text-rui-text-secondary"
      data-testid="annual-receipt-units-hint"
      role="status"
    >
      <p>{{ t('history.annual_close.receipt_units_hint') }}</p>
      <p>{{ t('history.annual_close.receipt_units_pooling') }}</p>
    </div>
    <div
      v-for="(row, index) in overrides"
      :key="rowKey(row)"
      class="flex items-start gap-2"
    >
      <div class="grid min-w-0 flex-1 gap-3 md:grid-cols-3">
        <RuiTextField
          v-model.trim="row.ref"
          :label="t('history.annual_close.reference')"
          :error-messages="errors(`overrides.${index}.ref`)"
          data-testid="annual-override-ref"
          dense
        />
        <RuiMenuSelect
          v-model="row.treatment"
          :options="overrideTreatments"
          key-attr="value"
          text-attr="label"
          :label="t('history.annual_close.treatment.label')"
          :error-messages="errors(`overrides.${index}.treatment`)"
          data-testid="annual-override-treatment"
          dense
        />
        <RuiTextField
          v-model="row.reason"
          :label="t('history.annual_close.reason')"
          :error-messages="errors(`overrides.${index}.reason`)"
          data-testid="annual-override-reason"
          dense
        />
      </div>
      <RuiButton
        class="mt-6"
        icon
        variant="text"
        :aria-label="t('history.annual_close.remove_override', { number: index + 1 })"
        data-testid="annual-remove-override"
        @click="overrides.splice(index, 1)"
      >
        <RuiIcon name="lu-trash-2" />
      </RuiButton>
    </div>
    <details :open="showImports">
      <summary class="cursor-pointer text-body-2 font-medium text-rui-link">
        {{ t('history.annual_close.imports') }}
      </summary>
      <div class="mt-3 grid gap-4 md:grid-cols-2 xl:grid-cols-3">
        <div class="flex min-w-0 flex-col gap-3">
          <p class="text-body-2 text-rui-text-secondary">
            {{ t('history.annual_close.prices_csv_hint') }}
          </p>
          <AnnualCsvInput
            v-model="pricesCsv"
            v-model:pending="pendingPrices"
            :label="t('history.annual_close.prices_csv')"
            columns="asset,timestamp,price,reason"
            :errors="errors('pricesCsv')"
            data-testid="annual-prices-csv"
          />
        </div>
        <div class="flex min-w-0 flex-col gap-3">
          <p class="text-body-2 text-rui-text-secondary">
            {{ t('history.annual_close.mappings_csv_hint') }}
          </p>
          <AnnualCsvInput
            v-model="mappingsCsv"
            v-model:pending="pendingMappings"
            :label="t('history.annual_close.mappings_csv')"
            columns="asset,pool"
            :errors="errors('mappingsCsv')"
            data-testid="annual-mappings-csv"
          />
        </div>
        <div class="flex min-w-0 flex-col gap-3">
          <p class="text-body-2 text-rui-text-secondary">
            {{ t('history.annual_close.overrides_csv_hint') }}
          </p>
          <AnnualCsvInput
            v-model="overridesCsv"
            v-model:pending="pendingOverrides"
            :label="t('history.annual_close.overrides_csv')"
            columns="ref,treatment,reason"
            :errors="errors('overridesCsv')"
            data-testid="annual-overrides-csv"
          />
        </div>
      </div>
    </details>
  </div>
</template>
