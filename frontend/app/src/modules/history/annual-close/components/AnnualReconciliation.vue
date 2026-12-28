<script setup lang="ts">
import { RuiButton, RuiCheckbox, RuiIcon, RuiMenuSelect, RuiTextField } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { useI18n } from 'vue-i18n';
import { type AnnualFormState, rowKey, type TreatmentOption } from '../annual-form';
import AnnualCsvInput from './AnnualCsvInput.vue';

const rules = defineModel<AnnualFormState['rules']>('rules', { required: true });
const settlements = defineModel<AnnualFormState['settlements']>('settlements', { required: true });
const adjustmentsCsv = defineModel<string>('adjustmentsCsv', { required: true });
const pending = defineModel<boolean>('pending', { required: true });

defineProps<{
  errors: (path: string) => string[];
  treatments: TreatmentOption[];
}>();

const { t } = useI18n({ useScope: 'global' });

function addSettlement(): void {
  get(settlements).push({ allocatedEur: '', amount: '', bookedEur: '', currency: 'EUR', date: '', feeBooked: false, invoice: '', ref: '', reviewReason: '' });
}
</script>

<template>
  <div class="flex flex-col gap-4">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h3 class="text-subtitle-1 font-medium">
        {{ t('history.annual_close.reconciliation') }}
      </h3>
      <div class="flex flex-wrap gap-2">
        <RuiButton
          size="sm"
          variant="outlined"
          data-testid="annual-add-rule"
          @click="rules.push({ category: '', contains: '', reason: '' })"
        >
          {{ t('history.annual_close.add_rule') }}
        </RuiButton>
        <RuiButton
          size="sm"
          variant="outlined"
          data-testid="annual-add-settlement"
          @click="addSettlement()"
        >
          {{ t('history.annual_close.add_settlement') }}
        </RuiButton>
      </div>
    </div>

    <p
      v-if="rules.length > 0"
      class="text-body-2 text-rui-text-secondary"
    >
      {{ t('history.annual_close.rule_hint') }}
    </p>
    <div
      v-for="(row, index) in rules"
      :key="rowKey(row)"
      class="flex items-start gap-2"
    >
      <div class="grid min-w-0 flex-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
        <RuiTextField
          v-model="row.category"
          :label="t('common.category')"
          :error-messages="errors(`rules.${index}.category`)"
          data-testid="annual-rule-category"
          dense
        />
        <RuiTextField
          v-model="row.contains"
          :label="t('history.annual_close.contains')"
          :error-messages="errors(`rules.${index}.contains`)"
          data-testid="annual-rule-contains"
          dense
        />
        <RuiMenuSelect
          v-model="row.treatment"
          :options="treatments"
          key-attr="value"
          text-attr="label"
          :label="t('history.annual_close.treatment.label')"
          :error-messages="errors(`rules.${index}.treatment`)"
          data-testid="annual-rule-treatment"
          dense
        />
        <RuiTextField
          v-model="row.reason"
          :label="t('history.annual_close.reason')"
          :error-messages="errors(`rules.${index}.reason`)"
          data-testid="annual-rule-reason"
          dense
        />
      </div>
      <RuiButton
        class="mt-6"
        icon
        variant="text"
        :aria-label="t('history.annual_close.remove_rule', { number: index + 1 })"
        data-testid="annual-remove-rule"
        @click="rules.splice(index, 1)"
      >
        <RuiIcon name="lu-trash-2" />
      </RuiButton>
    </div>

    <p
      v-if="settlements.length > 0"
      class="text-body-2 text-rui-text-secondary"
    >
      {{ t('history.annual_close.settlement_hint') }}
    </p>
    <div
      v-for="(row, index) in settlements"
      :key="rowKey(row)"
      class="flex items-start gap-2"
    >
      <div class="grid min-w-0 flex-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
        <RuiTextField
          v-model="row.ref"
          :label="t('history.annual_close.reference')"
          :error-messages="errors(`settlements.${index}.ref`)"
          data-testid="annual-settlement-ref"
          dense
        />
        <RuiTextField
          v-model="row.invoice"
          :label="t('history.annual_close.invoice')"
          :error-messages="errors(`settlements.${index}.invoice`)"
          data-testid="annual-settlement-invoice"
          dense
        />
        <RuiTextField
          v-model="row.date"
          type="date"
          :label="t('history.annual_close.invoice_date')"
          :error-messages="errors(`settlements.${index}.date`)"
          data-testid="annual-settlement-date"
          dense
        />
        <RuiTextField
          v-model.trim="row.currency"
          :label="t('history.annual_close.invoice_currency')"
          :error-messages="errors(`settlements.${index}.currency`)"
          data-testid="annual-settlement-currency"
          dense
        />
        <RuiTextField
          v-model.trim="row.amount"
          inputmode="decimal"
          :label="t('history.annual_close.invoice_amount')"
          :error-messages="errors(`settlements.${index}.amount`)"
          data-testid="annual-settlement-amount"
          dense
        />
        <RuiTextField
          v-model.trim="row.bookedEur"
          inputmode="decimal"
          :label="t('history.annual_close.booked_eur')"
          :error-messages="errors(`settlements.${index}.bookedEur`)"
          data-testid="annual-settlement-booked"
          dense
        />
        <RuiTextField
          v-model.trim="row.allocatedEur"
          inputmode="decimal"
          :label="t('history.annual_close.allocated_eur')"
          :error-messages="errors(`settlements.${index}.allocatedEur`)"
          data-testid="annual-settlement-allocated"
          dense
        />
        <RuiTextField
          v-model.trim="row.reviewReason"
          :label="t('history.annual_close.settlement_review')"
          :error-messages="errors(`settlements.${index}.reviewReason`)"
          data-testid="annual-settlement-review"
          dense
        />
        <RuiCheckbox
          v-model="row.feeBooked"
          color="primary"
          data-testid="annual-settlement-fee"
        >
          {{ t('history.annual_close.fee_booked') }}
        </RuiCheckbox>
      </div>
      <RuiButton
        class="mt-6"
        icon
        variant="text"
        :aria-label="t('history.annual_close.remove_settlement', { number: index + 1 })"
        data-testid="annual-remove-settlement"
        @click="settlements.splice(index, 1)"
      >
        <RuiIcon name="lu-trash-2" />
      </RuiButton>
    </div>
    <details :open="!!adjustmentsCsv || errors('adjustmentsCsv').length > 0">
      <summary class="cursor-pointer text-body-2 font-medium text-rui-link">
        {{ t('history.annual_close.corrections') }}
      </summary>
      <p class="my-3 text-body-2 text-rui-text-secondary">
        {{ t('history.annual_close.corrections_hint') }}
      </p>
      <AnnualCsvInput
        v-model="adjustmentsCsv"
        v-model:pending="pending"
        :label="t('history.annual_close.corrections_csv')"
        :columns="t('history.annual_close.corrections_columns')"
        :errors="errors('adjustmentsCsv')"
        data-testid="annual-adjustments-csv"
      />
    </details>
  </div>
</template>
