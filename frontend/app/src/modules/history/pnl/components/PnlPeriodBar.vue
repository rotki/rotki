<script setup lang="ts">
import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import type { CostBasisMethod } from '@/modules/settings/types/user-settings';
import { RuiButton, RuiButtonGroup, RuiIcon, RuiMenu } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import PnlFilters from '@/modules/history/pnl/components/PnlFilters.vue';
import PnlSpending from '@/modules/history/pnl/components/PnlSpending.vue';
import { pnlFilterKey } from '@/modules/history/pnl/pnl-filters';
import {
  ALL_TIME_YEAR,
  CUSTOM_YEAR,
  CustomRangeError,
  getOlderYears,
  getRecentYears,
  isQuarterInFuture,
} from '@/modules/history/pnl/pnl-period';
import { useCostBasisMethod } from '@/modules/settings/accounting/use-cost-basis-method';
import { Quarter } from '@/modules/settings/types/frontend-settings';
import DateTimeRangePicker from '@/modules/shell/components/inputs/DateTimeRangePicker.vue';

const year = defineModel<string>('year', { required: true });
const quarter = defineModel<Quarter>('quarter', { required: true });
const customStart = defineModel<number | undefined>('customStart');
const customEnd = defineModel<number | undefined>('customEnd');

const {
  customRangeError = null,
  filter,
  method,
  profitCurrency,
  spending,
  updating = false,
  utcRangeLabel,
  walletBased = undefined,
} = defineProps<{
  customRangeError?: CustomRangeError | null;
  filter?: PnlSummaryFilter;
  method?: CostBasisMethod;
  profitCurrency?: string;
  spending?: PnlReportSummary['spending'];
  updating?: boolean;
  utcRangeLabel: string | null;
  walletBased?: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatMethod } = useCostBasisMethod();

const recentYears: string[] = getRecentYears();
const olderYears: string[] = getOlderYears();
const isCustom = computed<boolean>(() => get(year) === CUSTOM_YEAR);
const isSpecificYear = computed<boolean>(() => get(year) !== ALL_TIME_YEAR && !get(isCustom));
const isOlderYearSelected = computed<boolean>(() => olderYears.includes(get(year)));

/** The exact range and how it is calculated. An invalid custom range has no range to show. */
const periodSummary = computed<string>(() => {
  const parts: string[] = [];
  if (!customRangeError)
    parts.push(utcRangeLabel ?? t('history.pnl.period.all_time_utc'));
  if (method && profitCurrency)
    parts.push(formatMethod(method), profitCurrency);
  if (method && walletBased !== undefined)
    parts.push(walletBased ? t('history.pnl.cost_basis.wallet') : t('history.pnl.cost_basis.global'));
  return parts.join(' · ');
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

function selectOlderYear(selectedYear: string): void {
  set(year, selectedYear);
}
</script>

<template>
  <div
    class="flex flex-col gap-3 rounded-rui-card border border-rui-divider bg-rui-surface p-4"
    data-testid="pnl-period-bar"
  >
    <div class="flex flex-wrap items-center gap-x-3 gap-y-2">
      <RuiButtonGroup
        v-model="year"
        required
        variant="segmented"
        size="sm"
        class="flex-wrap [&>button]:h-7"
        role="group"
        :aria-label="t('history.pnl.period.label')"
        data-testid="pnl-period-years"
      >
        <RuiButton
          :model-value="ALL_TIME_YEAR"
          :aria-pressed="year === ALL_TIME_YEAR"
          data-testid="pnl-period-all-time"
        >
          {{ t('history.pnl.period.all_time') }}
        </RuiButton>
        <RuiButton
          v-for="item in recentYears"
          :key="item"
          :model-value="item"
          :aria-pressed="year === item"
          :data-testid="`pnl-year-${item}`"
        >
          {{ item }}
        </RuiButton>
        <RuiMenu
          :options="{ placement: 'bottom-start' }"
          close-on-content-click
        >
          <template #activator="{ attrs }">
            <RuiButton
              v-bind="attrs"
              :model-value="isOlderYearSelected ? year : undefined"
              class="h-7"
              data-testid="pnl-period-older"
            >
              {{ isOlderYearSelected ? year : t('history.pnl.period.older') }}
              <template #append>
                <RuiIcon
                  name="lu-chevron-down"
                  size="14"
                />
              </template>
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
        variant="segmented"
        size="sm"
        class="flex-wrap [&>button]:h-7"
        role="group"
        :aria-label="t('history.pnl.period.quarter_label')"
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

      <div
        v-if="periodSummary"
        class="flex items-center gap-1.5 text-xs text-rui-text-secondary tabular-nums 2xl:ml-auto"
        data-testid="pnl-period-summary"
      >
        <RuiIcon
          name="lu-calendar"
          size="14"
          class="shrink-0"
        />
        {{ periodSummary }}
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
    <PnlFilters />
    <PnlSpending
      v-if="spending?.assets.length && profitCurrency"
      :key="pnlFilterKey(filter)"
      :filter="filter"
      :updating="updating"
      :spending="spending"
      :currency="profitCurrency"
    />
  </div>
</template>
