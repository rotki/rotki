<script setup lang="ts">
import { RuiButton, RuiButtonGroup, RuiDateTimePicker } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import dayjs from 'dayjs';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import {
  AsOfPreset,
  asOfTimestamp,
  type DateKey,
  presetDateKey,
  toDateKey,
} from '@/modules/statistics/historical-balances/as-of-date';

interface PresetOption {
  preset: AsOfPreset;
  day: DateKey;
  label: string;
}

const day = defineModel<DateKey>({ required: true });
const { today } = defineProps<{ today: number }>();

const { t } = useI18n({ useScope: 'global' });

/**
 * The picker works in unix seconds and shows the as-of time the day stands for, so it never reads
 * as the day's start. The page only keeps the day, so any time picked is dropped, and clearing the
 * picker keeps the current day, since a balance needs a date to be read as of.
 */
const pickerValue = computed<number | undefined>({
  get: () => asOfTimestamp(get(day), dayjs().unix()),
  set: (value: number | undefined) => {
    if (value === undefined)
      return;
    set(day, toDateKey(value));
  },
});

const presets = computed<PresetOption[]>(() => {
  const yearEnd = (preset: AsOfPreset): { day: DateKey; year: number } => {
    const presetDay = presetDateKey(preset, today);
    return { day: presetDay, year: dayjs(presetDay).year() };
  };
  const lastYear = yearEnd(AsOfPreset.END_OF_LAST_YEAR);
  const yearBefore = yearEnd(AsOfPreset.END_OF_YEAR_BEFORE);
  return [
    { day: presetDateKey(AsOfPreset.TODAY, today), label: t('historical_balances.as_of.today'), preset: AsOfPreset.TODAY },
    { day: lastYear.day, label: t('historical_balances.as_of.end_of_year', { year: lastYear.year }), preset: AsOfPreset.END_OF_LAST_YEAR },
    { day: yearBefore.day, label: t('historical_balances.as_of.end_of_year', { year: yearBefore.year }), preset: AsOfPreset.END_OF_YEAR_BEFORE },
  ];
});
</script>

<template>
  <div class="flex flex-wrap items-end gap-3">
    <RuiDateTimePicker
      v-model="pickerValue"
      class="w-56"
      type="epoch"
      max-date="now"
      partial-time="end"
      :label="t('historical_balances.as_of.label')"
      details="hidden"
      data-testid="historical-balances-as-of-picker"
    />
    <RuiButtonGroup
      v-model="day"
      variant="segmented"
      required
      data-testid="historical-balances-presets"
    >
      <RuiButton
        v-for="option in presets"
        :key="option.preset"
        :model-value="option.day"
        :data-testid="`historical-balances-preset-${option.preset}`"
      >
        {{ option.label }}
      </RuiButton>
    </RuiButtonGroup>
  </div>
</template>
