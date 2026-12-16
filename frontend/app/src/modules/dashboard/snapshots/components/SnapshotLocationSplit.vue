<script setup lang="ts">
import { BigNumber, Zero } from '@rotki/common';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import LocationSelector from '@/modules/balances/LocationSelector.vue';
import { parseNumericInput } from '@/modules/core/common/data/bignumbers';
import SnapshotFiatDisplay from '@/modules/dashboard/snapshots/components/SnapshotFiatDisplay.vue';
import { useHistoricFiatConversion } from '@/modules/dashboard/snapshots/composables/use-historic-fiat-conversion';
import { convertFiatToUsd, convertUsdToFiat } from '@/modules/dashboard/snapshots/utils/snapshot-fx';
import { approxEqualUsd, type LocationSplit } from '@/modules/dashboard/snapshots/utils/snapshot-math';
import { useSetting } from '@/modules/settings/use-setting';
import AmountInput from '@/modules/shell/components/inputs/AmountInput.vue';

/** The resolved split in USD; the first row absorbs rounding so it sums to `total`. */
const splits = defineModel<LocationSplit[]>({ required: true });
/** Whether the split is complete (every row filled, no dupes, sums to `total`). */
const valid = defineModel<boolean>('valid', { default: false });

const { hint, locations, maxPerLocation = {}, timestamp, total, untitled = false } = defineProps<{
  /** Replaces the default hint, which describes splitting one balance. */
  hint?: string;
  /** Leaves the title out, for a split shown under a switch that already names it. */
  untitled?: boolean;
  /** The balance's full USD value that the split must add up to. */
  total: BigNumber;
  timestamp: number;
  /** Existing location names, offered as suggestions. */
  locations: string[];
  /**
   * Current USD subtotal of each location, the most a row may remove from it.
   * Empty for additive splits (add); set for removals so a portion can't drive a
   * location negative.
   */
  maxPerLocation?: Record<string, BigNumber>;
}>();

/** A single split row; `amount` is entered in the display (fiat) currency. */
interface SplitRow {
  location: string;
  amount: string;
  /**
   * The exact USD value of a filled row, shown read-only in place of the amount input. The input's
   * number mask cannot carry thirty-odd digits exactly, and a fiat round trip can land a hair above
   * the location's cap, either of which would fail the split.
   */
  filled?: BigNumber;
}

const { t } = useI18n({ useScope: 'global' });

const currencySymbol = useSetting('currencySymbol');
const { isUsd, rate } = useHistoricFiatConversion(() => timestamp);

const rows = ref<SplitRow[]>([{ amount: '', location: '' }, { amount: '', location: '' }]);

/**
 * Converts a display-currency input back into the stored USD value. A row the user has not typed a
 * number into yet counts as nothing allocated: this runs inside the totals, where a parse that
 * throws takes the whole dialog down with it.
 */
function toUsd(amount: string): BigNumber {
  const value = parseNumericInput(amount, Zero);
  return get(isUsd) ? value : convertFiatToUsd(value, get(rate));
}

function rowUsd(row: SplitRow): BigNumber {
  return row.filled ?? toUsd(row.amount);
}

const targetFiat = computed<BigNumber>(() => get(isUsd) ? total : convertUsdToFiat(total, get(rate)));
const allocatedUsd = computed<BigNumber>(() => get(rows).reduce((sum, row) => sum.plus(rowUsd(row)), Zero));
const remainingUsd = computed<BigNumber>(() => total.minus(get(allocatedUsd)));

/** The location's USD cap for a row, or undefined when uncapped (additive split). */
function capFor(location: string): BigNumber | undefined {
  return location ? maxPerLocation[location] : undefined;
}

/** The location's resulting subtotal after this row's removal (capped rows only). */
function remainingFor(row: SplitRow): BigNumber | null {
  const cap = capFor(row.location);
  return cap ? cap.minus(rowUsd(row)) : null;
}

/** A row exceeds its location's cap when it would remove more than it holds. */
function exceedsCap(row: SplitRow): boolean {
  const remaining = remainingFor(row);
  return remaining !== null && remaining.isNegative();
}

const isValid = computed<boolean>(() => {
  const current = get(rows);
  if (current.some(row => !row.location || (!row.amount && !row.filled)))
    return false;
  const names = current.map(row => row.location);
  if (new Set(names).size !== names.length)
    return false;
  if (current.some(row => exceedsCap(row)))
    return false;
  return approxEqualUsd(get(allocatedUsd), total);
});

/**
 * The split in USD. Every row but the first converts its fiat input directly; the
 * first row takes whatever is left of `total`, so the portions always sum exactly
 * to the balance's value (no fiat-round-trip drift breaking reconciliation).
 */
const result = computed<LocationSplit[]>(() => {
  const current = get(rows);
  const rest = current.slice(1).reduce((sum, row) => sum.plus(rowUsd(row)), Zero);
  return current.map((row, index) => ({
    location: row.location,
    usdValue: index === 0 ? total.minus(rest) : rowUsd(row),
  }));
});

/**
 * Fills a row with what is still left to allocate, up to all its location holds. When a value is
 * spread over several locations, nobody knows each share, but each location's subtotal is the most
 * it can give, so filling row by row adds up without typing the numbers.
 */
function fillAvailable(index: number): void {
  const current = get(rows);
  const cap = capFor(current[index].location);
  if (!cap)
    return;
  const others = current.reduce((sum, row, i) => (i === index ? sum : sum.plus(rowUsd(row))), Zero);
  const usd = BigNumber.min(cap, total.minus(others));
  if (!usd.isGreaterThan(0))
    return;
  set(rows, current.map((row, i) => (i === index ? { ...row, amount: '', filled: usd } : row)));
}

/** Drops a filled value so the row can be typed into again. */
function clearFilled(index: number): void {
  set(rows, get(rows).map((row, i) => (i === index ? { ...row, filled: undefined } : row)));
}

function addRow(): void {
  set(rows, [...get(rows), { amount: '', location: '' }]);
}

function removeRow(index: number): void {
  const current = [...get(rows)];
  current.splice(index, 1);
  set(rows, current);
}

/** Spreads the target value evenly across the current rows. */
function distribute(): void {
  const current = get(rows);
  const each = get(targetFiat).dividedBy(current.length).toFixed(2);
  set(rows, current.map(row => ({ ...row, amount: each, filled: undefined })));
}

watch([result, isValid], () => {
  set(splits, get(result));
  set(valid, get(isValid));
}, { deep: true, immediate: true });
</script>

<template>
  <div
    class="flex flex-col gap-3"
    data-testid="snapshot-location-split"
  >
    <div
      v-if="!untitled"
      class="text-subtitle-2"
    >
      {{ t('dashboard.snapshot.detail.split.title') }}
    </div>

    <div class="flex items-start justify-between gap-4">
      <p class="text-caption text-rui-text-secondary pt-1.5">
        {{ hint ?? t('dashboard.snapshot.detail.split.hint') }}
      </p>
      <RuiButton
        variant="text"
        color="primary"
        size="sm"
        class="shrink-0"
        data-testid="snapshot-location-split-distribute"
        @click="distribute()"
      >
        {{ t('dashboard.snapshot.detail.split.distribute') }}
      </RuiButton>
    </div>

    <div
      v-for="(row, index) in rows"
      :key="index"
      class="flex flex-col gap-1"
      data-testid="snapshot-location-split-row"
    >
      <div class="flex items-start gap-2">
        <LocationSelector
          v-model="row.location"
          class="flex-1"
          :items="locations"
          clearable
          dense
          details="hidden"
          :label="t('common.location')"
          data-testid="snapshot-location-split-location"
        />
        <div
          v-if="row.filled"
          class="w-40 h-10 flex items-center gap-1 px-3 rounded-sm border border-default"
          data-testid="snapshot-location-split-filled"
        >
          <SnapshotFiatDisplay
            class="flex-1 truncate"
            :value="row.filled"
            :timestamp="timestamp"
          />
          <RuiButton
            variant="text"
            icon
            size="sm"
            data-testid="snapshot-location-split-clear-fill"
            @click="clearFilled(index)"
          >
            <RuiIcon
              name="lu-x"
              size="14"
            />
          </RuiButton>
        </div>
        <AmountInput
          v-else
          v-model="row.amount"
          sensitive
          dense
          details="hidden"
          class="w-40"
          :label="t('common.value_in_symbol', { symbol: currencySymbol })"
          data-testid="snapshot-location-split-amount"
        />
        <RuiButton
          variant="text"
          icon
          size="sm"
          class="mt-7"
          :disabled="rows.length <= 1"
          @click="removeRow(index)"
        >
          <RuiIcon
            name="lu-trash-2"
            size="18"
          />
        </RuiButton>
      </div>
      <div
        v-if="capFor(row.location)"
        class="text-caption flex items-center gap-1 pl-1 text-rui-text-secondary"
        data-testid="snapshot-location-split-remaining-row"
      >
        {{ t('dashboard.snapshot.detail.split.available') }}
        <SnapshotFiatDisplay
          class="font-medium"
          :value="capFor(row.location)!"
          :timestamp="timestamp"
        />
        <RuiButton
          variant="text"
          color="primary"
          size="sm"
          class="py-0! px-1!"
          data-testid="snapshot-location-split-fill"
          @click="fillAvailable(index)"
        >
          {{ t('dashboard.snapshot.detail.split.fill_available') }}
        </RuiButton>
        <span class="border-l border-rui-text-disabled h-3 mx-1" />
        {{ t('dashboard.snapshot.detail.split.location_after') }}
        <SnapshotFiatDisplay
          class="font-medium"
          :class="{ 'text-rui-error': exceedsCap(row) }"
          :value="remainingFor(row)!"
          :timestamp="timestamp"
        />
      </div>
    </div>

    <div class="flex items-center justify-between">
      <RuiButton
        variant="text"
        color="primary"
        size="sm"
        data-testid="snapshot-location-split-add"
        @click="addRow()"
      >
        <template #prepend>
          <RuiIcon
            name="lu-circle-plus"
            size="18"
          />
        </template>
        {{ t('dashboard.snapshot.detail.split.add_row') }}
      </RuiButton>
      <div
        class="text-body-2"
        :class="valid ? 'text-rui-success' : 'text-rui-text-secondary'"
        data-testid="snapshot-location-split-remaining"
      >
        {{ t('dashboard.snapshot.detail.split.remaining') }}:
        <SnapshotFiatDisplay
          class="font-medium"
          :value="remainingUsd"
          :timestamp="timestamp"
        />
      </div>
    </div>
  </div>
</template>
