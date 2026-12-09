<script setup lang="ts">
import type { CostBasisMethod } from '@/modules/settings/types/user-settings';
import { RuiButton, RuiButtonGroup, RuiChip, RuiIcon, RuiMenu } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import {
  ALL_TIME_YEAR,
  CUSTOM_YEAR,
  CustomRangeError,
  getOlderYears,
  getRecentYears,
  isQuarterInFuture,
} from '@/modules/history/pnl/pnl-period';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import DateTimeRangePicker from '@/modules/shell/components/inputs/DateTimeRangePicker.vue';

const year = defineModel<string>('year', { required: true });
const quarter = defineModel<Quarter>('quarter', { required: true });
const customStart = defineModel<number | undefined>('customStart');
const customEnd = defineModel<number | undefined>('customEnd');

const {
  customRangeError = null,
  method,
  profitCurrency,
  utcRangeLabel,
} = defineProps<{
  customRangeError?: CustomRangeError | null;
  method?: CostBasisMethod;
  profitCurrency?: string;
  utcRangeLabel: string | null;
}>();

const { t } = useI18n({ useScope: 'global' });

const recentYears: string[] = getRecentYears();
const olderYears: string[] = getOlderYears();
const isAllTime = computed<boolean>(() => get(year) === ALL_TIME_YEAR);
const isCustom = computed<boolean>(() => get(year) === CUSTOM_YEAR);
const isSpecificYear = computed<boolean>(() => !get(isAllTime) && !get(isCustom));
const isOlderYearSelected = computed<boolean>(() => olderYears.includes(get(year)));

const rangeLabel = computed<string>(() => utcRangeLabel ?? t('history.pnl.period.all_time_utc'));

const calculationBadge = computed<string | null>(() => {
  if (!method || !profitCurrency)
    return null;
  return `${method.toUpperCase()} · ${profitCurrency}`;
});

const customStartErrorMessages = computed<string[]>(() => {
  if (customRangeError === CustomRangeError.START_IN_FUTURE)
    return [t('history.pnl.period.start_in_future')];
  if (customRangeError === CustomRangeError.INVERTED)
    return [t('generate.validation.end_after_start')];
  return [];
});

const subPeriods = computed<Array<{ disabled: boolean; id: Quarter; label: string }>>(() => {
  const selectedYear = get(year);
  return [
    { disabled: false, id: Quarter.ALL, label: t('history.pnl.period.quarter_all') },
    { disabled: isQuarterInFuture(selectedYear, Quarter.Q1), id: Quarter.Q1, label: 'Q1' },
    { disabled: isQuarterInFuture(selectedYear, Quarter.Q2), id: Quarter.Q2, label: 'Q2' },
    { disabled: isQuarterInFuture(selectedYear, Quarter.Q3), id: Quarter.Q3, label: 'Q3' },
    { disabled: isQuarterInFuture(selectedYear, Quarter.Q4), id: Quarter.Q4, label: 'Q4' },
  ];
});

const recentYearModel = computed<string | undefined>({
  get: () => (recentYears.includes(get(year)) ? get(year) : undefined),
  set: (value) => {
    if (value)
      set(year, value);
  },
});

const rangeModeModel = computed<string | undefined>({
  get: () => (get(isAllTime) || get(isCustom) ? get(year) : undefined),
  set: (value) => {
    if (value === ALL_TIME_YEAR || value === CUSTOM_YEAR)
      set(year, value);
  },
});

function selectOlderYear(selectedYear: string): void {
  set(year, selectedYear);
}
</script>

<template>
  <div
    class="flex flex-col gap-3 rounded-rui-card border border-rui-divider bg-rui-surface p-4"
    data-testid="pnl-period-bar"
  >
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap items-center gap-2">
        <RuiButtonGroup
          v-model="recentYearModel"
          variant="outlined"
          active-color="primary"
          size="sm"
          data-testid="pnl-period-years"
        >
          <RuiButton
            v-for="item in recentYears"
            :key="item"
            :model-value="item"
            :aria-pressed="year === item"
            :data-testid="`pnl-year-${item}`"
          >
            {{ item }}
          </RuiButton>
        </RuiButtonGroup>

        <RuiMenu
          :options="{ placement: 'bottom-start' }"
          close-on-content-click
        >
          <template #activator="{ attrs }">
            <RuiButton
              v-bind="attrs"
              variant="outlined"
              size="sm"
              :color="isOlderYearSelected ? 'primary' : undefined"
              data-testid="pnl-period-older"
            >
              <span class="flex items-center gap-1.5">
                {{ isOlderYearSelected ? year : t('history.pnl.period.older') }}
                <RuiIcon
                  name="lu-chevron-down"
                  size="14"
                />
              </span>
            </RuiButton>
          </template>
          <div class="flex flex-col">
            <RuiButton
              v-for="olderYear in olderYears"
              :key="olderYear"
              variant="list"
              size="sm"
              :aria-pressed="year === olderYear"
              :data-testid="`pnl-older-year-${olderYear}`"
              @click="selectOlderYear(olderYear)"
            >
              {{ olderYear }}
            </RuiButton>
          </div>
        </RuiMenu>

        <RuiButtonGroup
          v-model="rangeModeModel"
          variant="outlined"
          active-color="primary"
          size="sm"
          data-testid="pnl-period-modes"
        >
          <RuiButton
            :model-value="ALL_TIME_YEAR"
            :aria-pressed="isAllTime"
            data-testid="pnl-period-all-time"
          >
            {{ t('history.pnl.period.all_time') }}
          </RuiButton>
          <RuiButton
            :model-value="CUSTOM_YEAR"
            :aria-pressed="isCustom"
            data-testid="pnl-period-custom"
          >
            {{ t('history.pnl.period.custom') }}
          </RuiButton>
        </RuiButtonGroup>

        <RuiButtonGroup
          v-if="isSpecificYear"
          v-model="quarter"
          required
          variant="outlined"
          active-color="primary"
          size="sm"
          data-testid="pnl-period-quarters"
        >
          <RuiButton
            v-for="sub in subPeriods"
            :key="sub.id"
            :model-value="sub.id"
            :disabled="sub.disabled"
            :aria-pressed="quarter === sub.id"
            :data-testid="`pnl-quarter-${sub.id.toLowerCase()}`"
          >
            {{ sub.label }}
          </RuiButton>
        </RuiButtonGroup>
      </div>

      <div class="flex flex-wrap items-center gap-2 ml-auto">
        <RuiChip
          v-if="!customRangeError"
          size="sm"
          color="grey"
          variant="tonal"
          data-testid="pnl-period-utc-range"
        >
          <template #prepend>
            <RuiIcon
              name="lu-calendar"
              size="14"
            />
          </template>
          {{ rangeLabel }}
        </RuiChip>
        <RuiChip
          v-if="calculationBadge"
          size="sm"
          color="primary"
          variant="tonal"
          data-testid="pnl-calculation-badge"
        >
          {{ calculationBadge }}
        </RuiChip>
      </div>
    </div>

    <div
      v-if="isCustom"
      class="flex flex-col gap-1.5 pt-2 border-t border-rui-divider"
      data-testid="pnl-custom-range-picker"
    >
      <DateTimeRangePicker
        v-model:start="customStart"
        v-model:end="customEnd"
        allow-empty
        dense
        max-end-date="now"
        :start-error-messages="customStartErrorMessages"
      />
      <p
        class="text-xs text-rui-text-secondary"
        data-testid="pnl-custom-range-utc-hint"
      >
        {{ t('history.pnl.period.custom_utc_hint') }}
      </p>
    </div>
  </div>
</template>
