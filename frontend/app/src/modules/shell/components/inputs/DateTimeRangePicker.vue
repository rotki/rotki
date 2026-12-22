<script setup lang="ts">
import { RuiButton, RuiDateTimePicker } from '@rotki/ui-library';
import { createReusableTemplate, isDefined } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import dayjs, { type ManipulateType } from 'dayjs';
import { computed, nextTick } from 'vue';
import { useI18n } from 'vue-i18n';

interface QuickOption {
  label: string;
  unit: ManipulateType;
  value: number;
}

const start = defineModel<number | undefined>('start', { required: true });
const end = defineModel<number | undefined>('end', { required: true });

const { allowEmpty = false, constrainRange = true, dense = false, disabled = false, endErrorMessages = [], endLabel = '', maxEndDate, startErrorMessages = [], startLabel = '' } = defineProps<{
  allowEmpty?: boolean;
  /** Disable when the form validates the range so the model receives out-of-order edits. */
  constrainRange?: boolean;
  dense?: boolean;
  disabled?: boolean;
  endErrorMessages?: string[];
  endLabel?: string;
  maxEndDate?: number | 'now';
  startErrorMessages?: string[];
  startLabel?: string;
}>();

const { t } = useI18n({ useScope: 'global' });

const [DefineQuickOptions, ReuseQuickOptions] = createReusableTemplate();

const quickOptions: QuickOption[] = [
  { label: t('date_time_range_picker.last_12_hours'), unit: 'hour', value: 12 },
  { label: t('date_time_range_picker.last_24_hours'), unit: 'hour', value: 24 },
  { label: t('date_time_range_picker.last_7_days'), unit: 'day', value: 7 },
  { label: t('date_time_range_picker.last_1_month'), unit: 'month', value: 1 },
  { label: t('date_time_range_picker.last_90_days'), unit: 'day', value: 90 },
  { label: t('date_time_range_picker.last_6_months'), unit: 'day', value: 180 },
  { label: t('date_time_range_picker.last_1_year'), unit: 'year', value: 1 },
];

/** Let forms validate every four-digit year, including dates before the picker's default epoch. */
const firstYear = new Date('0000-01-01T00:00:00Z');

const startLabelComputed = computed<string>(() => startLabel || t('generate.labels.start_date'));
const endLabelComputed = computed<string>(() => endLabel || t('generate.labels.end_date'));

const invalidRange = computed<boolean>(() => {
  const startVal = get(start);
  const endVal = get(end);
  return constrainRange && isDefined(startVal) && isDefined(endVal) && startVal > endVal;
});

const startErrorMessagesComputed = computed<string[]>(() => {
  if (get(invalidRange)) {
    return [t('generate.validation.end_after_start')];
  }
  return startErrorMessages;
});

const endErrorMessagesComputed = computed<string[]>(() => {
  if (get(invalidRange)) {
    return [' '];
  }
  return endErrorMessages;
});

/**
 * Applies a quick range such as "last 7 days".
 *
 * @remarks
 * `end` is written before `start`, so the start picker's max-date constraint widens first.
 * Reversed, the transient `start > end` latches a validation error that `RuiDateTimePicker` only
 * clears on a `modelValue` change, never on a min/max prop change.
 */
function applyQuickOption(option: QuickOption): void {
  const now = dayjs();
  set(end, now.unix());
  nextTick(() => {
    set(start, now.subtract(option.value, option.unit).unix());
  });
}
</script>

<template>
  <div class="grid md:grid-cols-2 gap-4">
    <DefineQuickOptions>
      <div class="border-t border-default flex flex-col pt-2">
        <RuiButton
          v-for="option in quickOptions"
          :key="`${option.value}-${option.unit}`"
          variant="list"
          size="sm"
          @click="applyQuickOption(option)"
        >
          {{ option.label }}
        </RuiButton>
      </div>
    </DefineQuickOptions>
    <RuiDateTimePicker
      v-model="start"
      :label="startLabelComputed"
      :min-date="constrainRange ? undefined : firstYear"
      :max-date="constrainRange ? end || undefined : undefined"
      :disabled="disabled"
      :dense="dense"
      :allow-empty="allowEmpty"
      type="epoch"
      :error-messages="startErrorMessagesComputed"
    >
      <template #menu-content>
        <ReuseQuickOptions />
      </template>
    </RuiDateTimePicker>
    <RuiDateTimePicker
      v-model="end"
      :label="endLabelComputed"
      :min-date="constrainRange ? start || undefined : firstYear"
      :max-date="maxEndDate"
      :disabled="disabled"
      :dense="dense"
      :allow-empty="allowEmpty"
      type="epoch"
      :error-messages="endErrorMessagesComputed"
    >
      <template #menu-content>
        <ReuseQuickOptions />
      </template>
    </RuiDateTimePicker>
  </div>
</template>
