<script setup lang="ts">
import type { AnnualDetail, AnnualInputs, AnnualSummary } from '../types';
import { RuiAlert, RuiButton, RuiCard, RuiCheckbox, RuiMenuSelect, RuiTextArea, RuiTextField } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, reactive, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import ConfirmPopover from '@/modules/shell/components/ConfirmPopover.vue';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';
import { type AnnualFormState, type Draft, type OpeningChoice, openingChoice, type TreatmentOption, usesOpeningCsv, usesParent } from '../annual-form';
import { useAnnualForm } from '../use-annual-form';
import AnnualAdjustments from './AnnualAdjustments.vue';
import AnnualExternalImports from './AnnualExternalImports.vue';
import AnnualOpeningCsv from './AnnualOpeningCsv.vue';
import AnnualParentOpening from './AnnualParentOpening.vue';
import AnnualReconciliation from './AnnualReconciliation.vue';

const { calculate, calculating, draft, loadParent, refreshing = false, revisions } = defineProps<{
  calculate: (inputs: AnnualInputs) => Promise<AnnualDetail | undefined>;
  calculating: boolean;
  draft: Draft;
  loadParent: (identifier: number) => Promise<AnnualDetail>;
  refreshing?: boolean;
  revisions: AnnualSummary[];
}>();

const emit = defineEmits<{
  calculated: [revision: AnnualDetail];
  cancel: [];
  dirty: [value: boolean];
  refresh: [];
}>();

const { t } = useI18n({ useScope: 'global' });
const pending = reactive({ adjustmentsCsv: false, costsCsv: false, imports: false, mappingsCsv: false, overridesCsv: false, positionsCsv: false, pricesCsv: false });
const uploadPending = computed<boolean>(() => Object.values(pending).some(Boolean));
const { busy, dirty, errorCount, errors, failure, importConflict, onCalculate, selectedYear, state, touch } = useAnnualForm({
  calculate,
  calculated: revision => emit('calculated', revision),
  calculating: () => calculating || refreshing,
  draft,
  loadParent,
  revisions: () => revisions,
  uploadPending: () => get(uploadPending),
});

const unsaved = computed<boolean>(() => get(dirty) || get(uploadPending));
const opening = computed<OpeningChoice>(() => usesParent(state.opening) ? openingChoice(revisions, Number(get(selectedYear)) - 1, state.parentId) : {});

const treatments = computed<TreatmentOption[]>(() => [
  { label: t('history.annual_close.treatment.income'), value: 'income' },
  { label: t('history.annual_close.treatment.expense'), value: 'expense' },
  { label: t('history.annual_close.treatment.payment'), value: 'payment' },
  { label: t('history.annual_close.treatment.neutral'), value: 'neutral' },
  { label: t('history.annual_close.treatment.exclude'), value: 'exclude' },
  { label: t('history.annual_close.treatment.grant'), value: 'grant' },
  { label: t('history.annual_close.treatment.donation'), value: 'donation' },
  { label: t('history.annual_close.treatment.invoiced'), value: 'invoiced' },
]);

const openingOptions = computed<{ label: string; value: AnnualFormState['opening'] }[]>(() => [
  { label: t('history.annual_close.zero'), value: 'zero' },
  { label: t('history.annual_close.parent'), value: 'parent' },
  { label: t('history.annual_close.csv'), value: 'csv' },
  { label: t('history.annual_close.adjusted_parent'), value: 'adjusted_parent' },
]);

const policies = computed<{ label: string; value: AnnualFormState['policy'] }[]>(() => [
  { label: t('history.annual_close.cost'), value: 'cost' },
  { label: t('history.annual_close.lower_of_cost'), value: 'lower_of_cost' },
  { label: t('history.annual_close.annual_reset'), value: 'annual_reset' },
]);

watch(unsaved, value => emit('dirty', value), { immediate: true });
</script>

<template>
  <RuiCard data-testid="annual-form">
    <template #header>
      {{ draft.sourceId === undefined ? t('history.annual_close.prepare') : t('history.annual_close.revise', { identifier: draft.sourceId }) }}
    </template>
    <template #subheader>
      {{ t('history.annual_close.workflow') }}
    </template>
    <form
      data-testid="annual-inputs"
      novalidate
      class="flex flex-col gap-5"
      :aria-busy="busy"
      @submit.prevent="onCalculate()"
    >
      <fieldset
        class="flex min-w-0 flex-col gap-4"
        :disabled="busy"
        :inert="busy"
      >
        <div class="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
          <RuiTextField
            v-model="state.year"
            inputmode="numeric"
            maxlength="4"
            :label="t('history.annual_close.year')"
            :error-messages="errors('year')"
            data-testid="annual-year"
            @blur="touch('year')"
          />
          <RuiMenuSelect
            v-model="state.opening"
            :options="openingOptions"
            key-attr="value"
            text-attr="label"
            :disabled="uploadPending"
            :label="t('history.annual_close.opening')"
            data-testid="annual-opening"
          />
          <RuiMenuSelect
            v-model="state.policy"
            :options="policies"
            key-attr="value"
            text-attr="label"
            :label="t('history.annual_close.policy')"
            :error-messages="errors('policy')"
            data-testid="annual-policy"
          />
          <RuiTextField
            v-model.trim="state.threshold"
            inputmode="decimal"
            :label="t('history.annual_close.threshold')"
            :hint="t('history.annual_close.threshold_hint')"
            :error-messages="errors('threshold')"
            data-testid="annual-threshold"
            @blur="touch('threshold')"
          />
        </div>
        <p
          v-if="state.policy !== 'cost'"
          class="text-body-2 text-rui-text-secondary"
          data-testid="annual-policy-hint"
        >
          {{ t('history.annual_close.valuation_hint') }}
        </p>

        <RuiCheckbox
          v-model="state.poolCustody"
          color="primary"
          :hint="t('history.annual_close.pool_custody_hint')"
          :error-messages="errors('poolCustody')"
          data-testid="annual-pool-custody"
        >
          {{ t('history.annual_close.pool_custody') }}
        </RuiCheckbox>

        <RuiCheckbox
          :model-value="state.samePoolSwap === 'market'"
          color="primary"
          :hint="t('history.annual_close.swap_hint')"
          :error-messages="errors('samePoolSwap')"
          data-testid="annual-same-pool-swap"
          @update:model-value="state.samePoolSwap = $event ? 'market' : 'carry'"
        >
          {{ t('history.annual_close.same_pool_swap') }}
        </RuiCheckbox>

        <RuiAlert
          v-if="!usesParent(state.opening) && revisions.some(item => item.approved && item.year === Number(selectedYear) - 1)"
          type="warning"
          data-testid="annual-independent-warning"
        >
          {{ t('history.annual_close.independent_warning', { year: Number(selectedYear) - 1 }) }}
        </RuiAlert>
        <AnnualParentOpening
          v-if="usesParent(state.opening)"
          v-model="state.parentId"
          :year="Number(selectedYear)"
          :opening="opening"
          :errors="errors('parentId')"
          :busy="busy"
          :refreshing="refreshing"
          @refresh="emit('refresh')"
        />
        <AnnualOpeningCsv
          v-if="usesOpeningCsv(state.opening)"
          v-model:positions-csv="state.positionsCsv"
          v-model:costs-csv="state.costsCsv"
          v-model:pending-positions="pending.positionsCsv"
          v-model:pending-costs="pending.costsCsv"
          v-model:allow-rounding="state.allowOpeningRounding"
          v-model:reason="state.openingChangeReason"
          :adjusted="state.opening === 'adjusted_parent'"
          :errors="errors"
          @touch-reason="touch('openingChangeReason')"
        />
        <RuiTextField
          v-model="state.principalProtocols"
          :label="t('history.annual_close.protocols')"
          :hint="t('history.annual_close.protocols_hint')"
          :error-messages="errors('principalProtocols')"
          data-testid="annual-principal-protocols"
        />

        <AnnualExternalImports
          v-model:payments="state.payments"
          v-model:kusama="state.kusama"
          v-model:pending="pending.imports"
          :context="state"
          :errors="errors"
          :year-conflict="importConflict"
          :selected-year="selectedYear"
        />
        <AnnualAdjustments
          v-model:mappings="state.mappings"
          v-model:prices="state.prices"
          v-model:overrides="state.overrides"
          v-model:mappings-csv="state.mappingsCsv"
          v-model:overrides-csv="state.overridesCsv"
          v-model:prices-csv="state.pricesCsv"
          v-model:pending-mappings="pending.mappingsCsv"
          v-model:pending-overrides="pending.overridesCsv"
          v-model:pending-prices="pending.pricesCsv"
          :treatments="treatments"
          :year="state.year"
          :errors="errors"
          class="border-t border-default pt-4"
        />
        <AnnualReconciliation
          v-model:rules="state.rules"
          v-model:settlements="state.settlements"
          v-model:adjustments-csv="state.adjustmentsCsv"
          v-model:pending="pending.adjustmentsCsv"
          :errors="errors"
          :treatments="treatments"
        />
        <RuiTextArea
          v-model="state.notes"
          :label="t('history.annual_close.memo')"
          :rows="2"
          :error-messages="errors('notes')"
          data-testid="annual-notes"
        />
      </fieldset>
      <FailureStrip
        v-if="failure"
        v-bind="failure"
      />
      <div class="flex flex-wrap items-center gap-3">
        <span
          v-if="pending.imports"
          class="order-last text-body-2 text-rui-text-secondary"
        >
          {{ t('history.annual_close.external.pending') }}
        </span>
        <span
          v-if="errorCount"
          role="alert"
          class="order-last text-body-2 text-rui-error"
        >
          {{ t('history.annual_close.validation.review') }}
        </span>
        <template v-if="revisions.length > 0">
          <ConfirmPopover
            v-if="unsaved"
            :question="{ message: t('history.annual_close.discard'), confirmLabel: t('common.actions.discard') }"
            @confirm="emit('cancel')"
          >
            <template #activator="{ attrs }">
              <RuiButton
                variant="text"
                :disabled="busy"
                v-bind="attrs"
              >
                {{ t('common.actions.cancel') }}
              </RuiButton>
            </template>
          </ConfirmPopover>
          <RuiButton
            v-else
            variant="text"
            :disabled="busy"
            data-testid="annual-cancel"
            @click="emit('cancel')"
          >
            {{ t('common.actions.cancel') }}
          </RuiButton>
        </template>
        <RuiButton
          color="primary"
          type="submit"
          :loading="busy && !refreshing"
          :disabled="busy || uploadPending || importConflict || !!opening.conflict"
          data-testid="annual-calculate"
        >
          {{ t('history.annual_close.calculate') }}
        </RuiButton>
      </div>
    </form>
  </RuiCard>
</template>
