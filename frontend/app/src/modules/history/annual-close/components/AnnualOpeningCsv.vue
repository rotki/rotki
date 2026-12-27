<script setup lang="ts">
import { RuiAlert, RuiCheckbox, RuiTextArea } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';
import AnnualCsvInput from './AnnualCsvInput.vue';

const positionsCsv = defineModel<string>('positionsCsv', { required: true });
const costsCsv = defineModel<string>('costsCsv', { required: true });
const reason = defineModel<string>('reason', { required: true });
const allowRounding = defineModel<boolean>('allowRounding', { required: true });
const pendingPositions = defineModel<boolean>('pendingPositions', { required: true });
const pendingCosts = defineModel<boolean>('pendingCosts', { required: true });

defineProps<{
  adjusted: boolean;
  errors: (path: string) => string[];
}>();

const emit = defineEmits<{ 'touch-reason': [] }>();

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <div class="grid gap-4 md:grid-cols-2">
    <template v-if="adjusted">
      <RuiAlert
        class="md:col-span-2"
        type="warning"
        data-testid="annual-opening-warning"
      >
        {{ t('history.annual_close.opening_warning') }}
      </RuiAlert>
      <RuiTextArea
        v-model="reason"
        class="md:col-span-2"
        :label="t('history.annual_close.opening_reason')"
        :hint="t('history.annual_close.opening_reason_hint')"
        :error-messages="errors('openingChangeReason')"
        :rows="2"
        autocomplete="off"
        data-testid="annual-opening-reason"
        @blur="emit('touch-reason')"
      />
    </template>
    <AnnualCsvInput
      v-model="positionsCsv"
      v-model:pending="pendingPositions"
      :label="t('history.annual_close.positions_csv')"
      :columns="t('history.annual_close.positions_columns')"
      :errors="errors('positionsCsv')"
      data-testid="annual-positions-csv"
    />
    <AnnualCsvInput
      v-model="costsCsv"
      v-model:pending="pendingCosts"
      :label="t('history.annual_close.costs_csv')"
      :columns="t('history.annual_close.costs_columns')"
      :errors="errors('costsCsv')"
      data-testid="annual-costs-csv"
    />
    <RuiCheckbox
      v-model="allowRounding"
      color="primary"
      class="md:col-span-2"
      :hint="t('history.annual_close.rounding_hint')"
      :error-messages="errors('allowOpeningRounding')"
      data-testid="annual-opening-rounding"
    >
      {{ t('history.annual_close.rounding') }}
    </RuiCheckbox>
  </div>
</template>
